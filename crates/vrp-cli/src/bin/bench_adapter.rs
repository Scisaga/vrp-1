//! Offline evaluation adapter for native protobuf and ProtoJSON.
use prost::Message;
use serde_json::json;
use std::fs;
use std::io::{self, Write};
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};
use vrp_proto::engine::v1 as pb;

fn emit(value: serde_json::Value) {
    let mut out = io::stdout().lock();
    writeln!(out, "{value}").expect("write progress");
    out.flush().expect("flush progress");
}

fn run() -> Result<(), Box<dyn std::error::Error>> {
    emit(
        json!({"event":"process_started", "unix_ms":std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_secs_f64()*1000.0}),
    );
    let args: Vec<_> = std::env::args().collect();
    if args.len() < 4 {
        return Err("usage: vrp-bench-adapter freeze|pack|eval|eval-routes|solve|deadline input output [arguments]".into());
    }
    if args[1] == "deadline" {
        return deadline(&args[2..]);
    }
    let io_start = Instant::now();
    let mut request: pb::SolveRequest = if args[1] == "freeze-v1" {
        let value = serde_json::from_slice(&fs::read(&args[2])?)?;
        let mut imported = vrp_import_v1::import(&value)?;
        let mut request = std::mem::take(&mut imported.request);
        let mut coordinate_conflicts = 0;
        let overlay_edges = if let Some(path) = args.get(4) {
            let matrix_value = serde_json::from_slice(&fs::read(path)?)?;
            let matrix_import = vrp_import_v1::import(&matrix_value)?;
            if let (Some(problem), Some(other)) = (&request.problem, &matrix_import.request.problem)
            {
                let coords: std::collections::HashMap<_, _> = other
                    .locations
                    .iter()
                    .map(|p| (p.id.as_str(), (p.lng, p.lat)))
                    .collect();
                coordinate_conflicts = problem
                    .locations
                    .iter()
                    .filter(|p| {
                        coords
                            .get(p.id.as_str())
                            .is_some_and(|v| *v != (p.lng, p.lat))
                    })
                    .count();
            }
            if coordinate_conflicts == 0 {
                vrp_import_v1::fill_matrix_from(&matrix_value, &imported, &mut request)?
            } else {
                0
            }
        } else {
            0
        };
        let conversion = json!({"warnings":imported.warnings,"matrix_overlay_edges":overlay_edges,
            "paired_coordinate_conflicts":coordinate_conflicts,
            "matrix_policy":if coordinate_conflicts==0 {"paired matrix overlay, then frozen local fallback"} else {"paired coordinates differ: use original request and frozen local fallback only"},
            "problem_source":"original request; optional paired result supplies matrix only"});
        fs::write(
            std::path::Path::new(&args[3]).with_extension("conversion.json"),
            serde_json::to_vec_pretty(&conversion)?,
        )?;
        request
    } else {
        read_request(&args[2])?
    };
    let input_ms = io_start.elapsed().as_secs_f64() * 1000.0;
    if matches!(args[1].as_str(), "freeze" | "freeze-v1" | "pack") {
        vrp_model::materialize_matrices(&mut request)?;
        vrp_model::validate_ready_matrices(&request)?;
        let compiled = vrp_model::compile(&request)?;
        let weights = request
            .problem
            .as_mut()
            .ok_or("missing problem")?
            .weights
            .get_or_insert_with(Default::default);
        for constraint in vrp_core::constraint::ConstraintId::ALL {
            let weight = compiled.problem.weights.get(constraint);
            *vrp_model::weight_slot_mut(weights, constraint) = Some(pb::Weight {
                hard: weight.hard,
                medium: weight.medium,
                soft: weight.soft,
            });
        }
        if args[1] == "pack" {
            fs::write(&args[3], request.encode_to_vec())?;
        } else {
            fs::write(&args[3], serde_json::to_vec(&request)?)?;
        }
        return Ok(());
    }
    if args[1] == "eval-routes" {
        let path = args
            .get(4)
            .ok_or("eval-routes requires a Solution JSON file")?;
        request.initial_solution = Some(serde_json::from_slice(&fs::read(path)?)?);
    }
    if args[1] == "solve" {
        if args.len() != 9 {
            return Err("solve needs budget_ms seed threads strategy cancel_file".into());
        }
        let options = request.options.get_or_insert_with(Default::default);
        options.time_limit_ms = args[4].parse()?;
        options.seed = args[5].parse()?;
        options.threads = args[6].parse()?;
        options.search_strategy = args[7].parse()?;
        options.unimproved_stop_ms = 0;
        options.preset = 0;
    }
    vrp_model::validate_ready_matrices(&request)?;
    let begin = Instant::now();
    let compiled = vrp_model::compile(&request)?;
    let compile_ms = begin.elapsed().as_secs_f64() * 1000.0;
    emit(json!({"event":"ready", "input_ms":input_ms, "compile_ms":compile_ms}));
    if matches!(args[1].as_str(), "eval" | "eval-routes") {
        let solution = compiled
            .initial
            .clone()
            .unwrap_or_else(|| vrp_core::Solution::with_pinned(&compiled.problem));
        let e = vrp_core::oracle::evaluate(&compiled.problem, &solution);
        let result = vrp_model::build_result(&compiled, &solution, &e, pb::SolveStats::default());
        fs::write(&args[3], serde_json::to_vec(&result)?)?;
        return Ok(());
    }
    let monitor = vrp_core::search::SearchMonitor::with_history();
    let cancelled = AtomicBool::new(false);
    let done = AtomicBool::new(false);
    let solve_start = Instant::now();
    let mut model_total_ms = 0.0;
    let result = std::thread::scope(|scope| {
        let poller = scope.spawn(|| {
            while !done.load(Ordering::Acquire) {
                if std::path::Path::new(&args[8]).exists() {
                    cancelled.store(true, Ordering::Release);
                }
                for e in monitor.take_history() {
                    emit(
                        json!({"event":"incumbent", "elapsed_ms":e.elapsed.as_secs_f64()*1000.0,
                        "score":[e.score.hard,e.score.medium,e.score.soft], "assigned":e.assigned}),
                    );
                }
                std::thread::sleep(Duration::from_millis(50));
            }
        });
        let result = vrp_model::solve_observed(&compiled, &cancelled, Some(&monitor));
        model_total_ms = solve_start.elapsed().as_secs_f64() * 1000.0;
        done.store(true, Ordering::Release);
        poller.join().expect("progress thread");
        result
    })?;
    for e in monitor.take_history() {
        emit(
            json!({"event":"incumbent", "elapsed_ms":e.elapsed.as_secs_f64()*1000.0,
            "score":[e.score.hard,e.score.medium,e.score.soft], "assigned":e.assigned}),
        );
    }
    let solve_and_explain_ms = solve_start.elapsed().as_secs_f64() * 1000.0;
    let out_start = Instant::now();
    fs::write(&args[3], serde_json::to_vec(&result)?)?;
    emit(
        json!({"event":"finished", "solve_and_explain_ms":solve_and_explain_ms,
        "search_elapsed_ms":monitor.snapshot().map(|s| s.elapsed.as_secs_f64()*1000.0),
        "explain_and_result_ms":model_total_ms-result.stats.as_ref().map_or(0.0, |s| s.elapsed_ms as f64),
        "output_ms":out_start.elapsed().as_secs_f64()*1000.0, "stats":result.stats}),
    );
    Ok(())
}

fn read_request(path: &str) -> Result<pb::SolveRequest, Box<dyn std::error::Error>> {
    let bytes = fs::read(path)?;
    if Path::new(path).extension().is_some_and(|ext| ext == "pb") {
        Ok(pb::SolveRequest::decode(bytes.as_slice())?)
    } else {
        Ok(serde_json::from_slice(&bytes)?)
    }
}

fn deadline(args: &[String]) -> Result<(), Box<dyn std::error::Error>> {
    let [input, output, budget, reserve, seed, strategy] = args else {
        return Err("deadline requires input output budget_ms reserve_ms seed strategy".into());
    };
    let budget_ms: u64 = budget.parse()?;
    let budget = Duration::from_millis(budget_ms);
    let reserve = Duration::from_millis(reserve.parse()?);
    let seed = seed.parse()?;
    let strategy = pb::SearchStrategy::try_from(strategy.parse::<i32>()?)?;
    let monitor = vrp_core::SearchMonitor::with_history();
    let started = Instant::now();
    let request = read_request(input)?;
    let read_ms = started.elapsed();
    vrp_model::validate_ready_matrices(&request)?;
    let mut compiled = vrp_model::compile(&request)?;
    let ready = started.elapsed();
    let search_ms = u64::try_from(
        budget
            .saturating_sub(ready)
            .saturating_sub(reserve)
            .as_millis(),
    )?;
    if search_ms == 0 {
        emit(json!({
            "event": "deadline", "status": "setup_budget_exhausted", "budget_ms": budget_ms,
            "read_ms": millis(read_ms), "validate_compile_ms": millis(ready - read_ms),
            "request_ms": millis(ready), "delivered": false,
        }));
        return Ok(());
    }
    compiled.options.time_limit_ms = Some(search_ms);
    compiled.options.unimproved_stop_ms = None;
    compiled.options.seed = seed;
    compiled.options.threads = 1;
    compiled.options.search_strategy = strategy;
    let search_start = started.elapsed();
    let result = vrp_model::solve_observed(&compiled, &AtomicBool::new(false), Some(&monitor))?;
    // solve_observed verifies the final incremental score against the independent oracle.
    let evaluation_ready = started.elapsed();
    let hard = result.score.as_ref().ok_or("missing terminal score")?.hard;
    let auxiliary = &compiled.problem.execution.tickets;
    let unassigned = result
        .unassigned
        .iter()
        .filter(|entry| !auxiliary[entry.ticket as usize].auxiliary)
        .count();
    let unassigned_hard = result
        .constraints
        .iter()
        .find(|row| row.name == vrp_core::ConstraintId::TicketUnassigned.name())
        .and_then(|row| row.score.as_ref())
        .map_or(0, |score| score.hard);
    let unassigned_weight = compiled
        .problem
        .weights
        .get(vrp_core::ConstraintId::TicketUnassigned)
        .hard;
    if unassigned_hard != -i64::try_from(unassigned)? * unassigned_weight {
        return Err("unassigned hard penalty does not match the business unassigned count".into());
    }
    let business_tickets = auxiliary.iter().filter(|entry| !entry.auxiliary).count();
    let travel_seconds: i64 = result.routes.iter().map(|route| route.travel_time).sum();
    let bytes = result.encode_to_vec();
    let returned = started.elapsed();
    let qualified = hard == 0 && unassigned == 0;
    let engine = monitor.snapshot().map_or(Duration::ZERO, |row| row.elapsed);
    let events = monitor.take_history();
    let first_confirmed = events
        .iter()
        .find(|row| row.score.hard == 0 && row.assigned == compiled.problem.tickets.len());
    let status = if returned > budget {
        "timeout"
    } else if qualified {
        "delivered"
    } else {
        "business_standard_not_met"
    };
    fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(output)?
        .write_all(&bytes)?;
    emit(json!({
        "event": "deadline", "status": status, "budget_ms": budget_ms,
        "seed": seed, "search_quota_ms": search_ms, "strategy": strategy.as_str_name(),
        "read_ms": millis(read_ms), "validate_compile_ms": millis(ready - read_ms),
        "search_ms": millis(engine), "post_search_ms": millis((returned - search_start).saturating_sub(engine)),
        "check_encode_ms": millis(returned - evaluation_ready), "request_ms": millis(returned),
        "timeout_ms": millis(returned.saturating_sub(budget)),
        "oracle_verified": true, "delivered": status == "delivered",
        "business_tickets": business_tickets, "business_unassigned": unassigned, "travel_seconds": travel_seconds,
        "unassigned_hard": unassigned_hard, "other_hard": hard - unassigned_hard,
        "initial_score": events.first().map(|event| [event.score.hard, event.score.medium, event.score.soft]),
        "score": result.score, "stats": result.stats,
        "first_full_feasible_search_ms": first_confirmed.map(|row| millis(row.elapsed)),
        "first_full_feasible_upper_bound_request_ms": qualified.then_some(millis(returned)),
        "incumbents": events.iter().map(|row| {
            json!({"search_ms": millis(row.elapsed), "score": [row.score.hard, row.score.medium, row.score.soft], "assigned": row.assigned })
        }).collect::<Vec<_>>(),
    }));
    Ok(())
}

fn millis(duration: Duration) -> f64 {
    duration.as_secs_f64() * 1000.0
}

fn main() {
    if let Err(e) = run() {
        eprintln!("{e}");
        std::process::exit(1);
    }
}
