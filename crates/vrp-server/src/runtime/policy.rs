use super::operations::{beats_incumbent, check_policy_constraints};
use super::*;
use crate::operations as execution;
use std::collections::HashSet;

fn version(op: &pb::Operation, at: i64) -> pb::DecisionVersion {
    pb::DecisionVersion {
        revision: op.revision,
        scenario_version: op.scenario.as_ref().map_or(0, |s| s.version),
        execution_version: op.execution_version,
        plan_version: op.plan.as_ref().map_or(0, |p| p.version),
        at,
    }
}

fn same_snapshot(op: &pb::Operation, requested: &pb::DecisionVersion) -> bool {
    requested == &version(op, requested.at)
        && requested.at >= op.at
        && requested.at <= execution::at(op, now_ms())
}

fn route_solution(
    p: &engine::Problem,
    candidate: &pb::PolicyCandidate,
) -> Result<vrp_core::Solution> {
    if candidate.key.trim().is_empty() || candidate.key.len() > 256 {
        return Err(AppError::invalid("candidate key must have 1 to 256 bytes"));
    }
    let agents: HashMap<_, _> = p
        .agents
        .iter()
        .enumerate()
        .map(|(i, a)| (a.id.as_str(), i))
        .collect();
    let tickets: HashMap<_, _> = p
        .tickets
        .iter()
        .enumerate()
        .map(|(i, t)| (t.id.as_str(), i as u32))
        .collect();
    let mut solution = vrp_core::Solution::empty(agents.len());
    let mut seen = HashSet::new();
    for route in &candidate.routes {
        let a = *agents
            .get(route.agent_id.as_str())
            .ok_or_else(|| AppError::invalid("unknown route agent"))?;
        if !seen.insert(a) {
            return Err(AppError::invalid("duplicate route agent"));
        }
        for t in &route.ticket_ids {
            solution.routes[a].push(
                *tickets
                    .get(t.as_str())
                    .ok_or_else(|| AppError::invalid("unknown route ticket"))?,
            );
        }
    }
    if let Some(c) = &candidate.commitment {
        let ids = candidate
            .routes
            .iter()
            .find(|r| r.agent_id == c.agent_id)
            .map(|r| &r.ticket_ids)
            .ok_or_else(|| AppError::invalid("missing commitment route"))?;
        let pos = ids
            .iter()
            .position(|t| t == &c.ticket_id)
            .ok_or_else(|| AppError::invalid("missing committed ticket"))?;
        let prev = pos
            .checked_sub(1)
            .and_then(|i| ids.get(i))
            .map_or("", String::as_str);
        let next = ids.get(pos + 1).map_or("", String::as_str);
        if prev != c.previous_ticket_id || next != c.next_ticket_id {
            return Err(AppError::invalid("commitment and complete route disagree"));
        }
    }
    Ok(solution)
}

fn evaluate(
    input: &engine::SolveRequest,
    compiled: &vrp_model::Compiled,
    candidate: &pb::PolicyCandidate,
) -> Result<(vrp_core::oracle::Evaluation, engine::SolveResult)> {
    let sol = route_solution(execution::problem(input)?, candidate)?;
    sol.validate(&compiled.problem)
        .map_err(|e| AppError::conflict(e.0))?;
    let evaluation = vrp_core::oracle::evaluate(&compiled.problem, &sol);
    let result = vrp_model::build_result(
        compiled,
        &sol,
        &evaluation,
        engine::SolveStats {
            termination_reason: "policy_evaluation".into(),
            ..Default::default()
        },
    );
    Ok((evaluation, result))
}

impl Service {
    fn policy_projection(&self, op: &pb::Operation, at: i64) -> Result<engine::SolveRequest> {
        let reference = op
            .scenario
            .as_ref()
            .ok_or_else(|| AppError::conflict("no active scenario"))?;
        let business = self
            .get_scenario(&reference.scenario_id, reference.version)?
            .request
            .unwrap();
        let mut input = execution::project(
            &business,
            op,
            at,
            op.policy.as_ref().and_then(|p| p.options),
        )?;
        vrp_model::prepare_matrices(&mut input).map_err(|e| AppError::conflict(e.0))?;
        vrp_model::materialize_matrices(&mut input).map_err(|e| AppError::conflict(e.0))?;
        let p = input.problem.as_mut().expect("projected operation problem");
        let resolved = vrp_model::weights_from_proto(p.weights.as_ref());
        let mut weights = engine::ConstraintWeights::default();
        for constraint in vrp_core::ConstraintId::ALL {
            let actual = resolved.get(constraint);
            *vrp_model::weight_slot_mut(&mut weights, constraint) = Some(engine::Weight {
                hard: actual.hard,
                medium: actual.medium,
                soft: actual.soft,
            });
        }
        p.weights = Some(weights);
        Ok(input)
    }

    pub fn get_decision_context(&self, id: &str, revision: u64) -> Result<pb::DecisionContext> {
        let op = self.get_operation(id, revision)?;
        if op.closed {
            return Err(AppError::conflict("closed operation"));
        }
        let at = if revision == 0 {
            execution::at(&op, now_ms())
        } else {
            op.at
        };
        let remaining = self.policy_projection(&op, at)?;
        Ok(pb::DecisionContext {
            version: Some(version(&op, at)),
            operation: Some(op),
            remaining: Some(remaining),
        })
    }

    pub fn evaluate_policy_candidates(
        &self,
        req: pb::EvaluatePolicyCandidatesRequest,
    ) -> Result<pb::PolicyEvaluations> {
        let v = req
            .version
            .as_ref()
            .ok_or_else(|| AppError::invalid("version is required"))?;
        let op = self.get_operation(&req.scenario_id, 0)?;
        if op.closed || !same_snapshot(&op, v) {
            return Err(AppError::conflict("stale decision snapshot"));
        }
        if req.candidates.is_empty() || req.candidates.len() > 256 {
            return Err(AppError::invalid(
                "a batch must contain 1 to 256 candidates",
            ));
        }
        let mut keys = HashSet::new();
        let input = self.policy_projection(&op, v.at)?;
        let compiled = vrp_model::compile(&input).map_err(|e| AppError::conflict(e.0))?;
        let mut results = Vec::with_capacity(req.candidates.len());
        for candidate in &req.candidates {
            if !keys.insert(&candidate.key) {
                return Err(AppError::invalid("duplicate candidate key"));
            }
            let (result, rejection, would_adopt) = match evaluate(&input, &compiled, candidate) {
                Ok((evaluation, result)) => {
                    let rejection = check_policy_constraints(&evaluation, false).err();
                    let would_adopt = rejection.is_none()
                        && op.policy.as_ref().is_some_and(|p| p.auto_adopt)
                        && beats_incumbent(&op, &input, &compiled, &evaluation);
                    (Some(result), rejection, would_adopt)
                }
                Err(error) => (None, Some(error), false),
            };
            results.push(pb::PolicyEvaluation {
                key: candidate.key.clone(),
                result,
                rejection: rejection.map(|e| e.envelope()),
                would_adopt,
            });
        }
        Ok(pb::PolicyEvaluations {
            version: req.version,
            candidates: results,
        })
    }

    pub fn apply_policy_candidate(
        &self,
        req: pb::ApplyPolicyCandidateRequest,
    ) -> Result<pb::PolicyReceipt> {
        if req.request_id.is_empty()
            || req.request_id.len() > 128
            || req.actor.trim().is_empty()
            || req.actor.len() > 256
        {
            return Err(AppError::invalid(
                "request_id and actor are required and must fit their limits",
            ));
        }
        let v = req
            .version
            .as_ref()
            .ok_or_else(|| AppError::invalid("version is required"))?;
        let candidate = req
            .candidate
            .as_ref()
            .ok_or_else(|| AppError::invalid("candidate is required"))?;
        let fingerprint = Sha256::digest(req.encode_to_vec());
        if let Some(receipt) =
            self.state()?
                .store
                .policy_receipt(&req.scenario_id, &req.request_id, &fingerprint)?
        {
            return Ok(receipt);
        }
        let op = self.get_operation(&req.scenario_id, 0)?;
        let mut receipt = pb::PolicyReceipt {
            key: candidate.key.clone(),
            revision: op.revision,
            plan_version: op.plan.as_ref().map_or(0, |p| p.version),
            ..Default::default()
        };
        let mut accepted = None;
        let at = execution::at(&op, now_ms());
        if op.closed || !same_snapshot(&op, v) {
            receipt.outcome = pb::PolicyOutcome::Stale as i32;
            receipt.reason = "decision snapshot changed".into();
        } else if req.deadline_unix_ms > 0 && now_ms() >= req.deadline_unix_ms {
            receipt.outcome = pb::PolicyOutcome::Expired as i32;
            receipt.reason = "decision deadline elapsed".into();
        } else if !op.policy.as_ref().is_some_and(|p| p.auto_adopt) {
            receipt.outcome = pb::PolicyOutcome::Rejected as i32;
            receipt.reason = "automatic adoption is disabled".into();
        } else {
            let input = self.policy_projection(&op, at)?;
            let compiled = vrp_model::compile(&input).map_err(|e| AppError::conflict(e.0))?;
            match evaluate(&input, &compiled, candidate).and_then(|(evaluation, result)| {
                check_policy_constraints(&evaluation, false)?;
                Ok((evaluation, result))
            }) {
                Err(e) => {
                    receipt.outcome = pb::PolicyOutcome::Rejected as i32;
                    receipt.reason = e.message;
                }
                Ok((ev, _)) if !beats_incumbent(&op, &input, &compiled, &ev) => {
                    receipt.outcome = pb::PolicyOutcome::Kept as i32;
                    receipt.reason = "incumbent wins automatic comparison".into();
                }
                Ok((ev, result)) => {
                    accepted = Some((input, ev, result));
                }
            }
        }
        let mut state = self.state()?;
        self.accepting()?;
        state.store.atomic(|store| {
            if let Some(old) =
                store.policy_receipt(&req.scenario_id, &req.request_id, &fingerprint)?
            {
                return Ok(old);
            }
            let mut latest = store
                .operation(&req.scenario_id, 0)?
                .ok_or_else(|| AppError::conflict("operation disappeared"))?;
            receipt.revision = latest.revision;
            receipt.plan_version = latest.plan.as_ref().map_or(0, |p| p.version);
            if latest.revision != op.revision {
                receipt.outcome = pb::PolicyOutcome::Stale as i32;
                receipt.reason = "operation changed during evaluation".into();
            } else if req.deadline_unix_ms > 0 && now_ms() >= req.deadline_unix_ms {
                receipt.outcome = pb::PolicyOutcome::Expired as i32;
                receipt.reason = "decision deadline elapsed".into();
            } else if let Some((input, ev, result)) = accepted {
                let stamp = now_ms();
                let mut job = store.insert_job(
                    pb::Job {
                        scenario: latest.scenario.clone(),
                        execution_basis: Some(pb::ExecutionBasis {
                            scenario_id: req.scenario_id.clone(),
                            execution_version: latest.execution_version,
                            plan_version: receipt.plan_version,
                            at,
                        }),
                        revision: 1,
                        kind: pb::JobKind::PolicyCandidate as i32,
                        actor: req.actor.clone(),
                        reason: candidate.key.clone(),
                        created_unix_ms: stamp,
                        ..Default::default()
                    },
                    &input.encode_to_vec(),
                    "",
                    &fingerprint,
                )?;
                job.state = pb::JobState::Succeeded as i32;
                job.has_result = true;
                job.started_unix_ms = stamp;
                job.finished_unix_ms = stamp;
                job.score = result.score;
                job.stats = result.stats.clone();
                store.update(&job, Some(&result.encode_to_vec()))?;
                let published =
                    execution::published(&input, &ev, &latest, &job.id, &req.actor, stamp)?;
                receipt.plan_version = published.version;
                latest.plan = Some(published);
                latest.latest_job_id = job.id.clone();
                latest.needs_replan = false;
                latest.plan_stale = false;
                latest.planning_error = None;
                latest.revision += 1;
                store.save_operation(&latest, "policy_adopt", &req.encode_to_vec(), None, &[])?;
                receipt.outcome = pb::PolicyOutcome::Adopted as i32;
                receipt.job_id = job.id;
                receipt.revision = latest.revision;
            }
            store.save_policy_receipt(&req.scenario_id, &req.request_id, &fingerprint, &receipt)?;
            Ok(receipt)
        })
    }
}
