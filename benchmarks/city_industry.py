"""Freeze, verify, time, and summarize the native city-industry scenarios."""
import argparse
from collections import Counter
import copy
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import platform
import shutil
import statistics
import subprocess

from city_industry_cases import CityRoads, DAY_END, PROFILES, case_seed, plan
from generate import digest, write_json
from run import read
from validate import num, score_of


ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "benchmarks/city_industry.json"
CORPUS = ROOT / "corpus/city-industry-matrix"
DEFAULT_ADAPTER = ROOT / "target/release/vrp-bench-adapter.exe"
VARIANTS = ("base", "combined", "critical")
EXECUTION_INDUSTRY = dict(zip(("shanghai", "chongqing", "chengdu", "guangzhou"), PROFILES))


def adapter_run(adapter, *arguments, timeout=60):
    run = subprocess.run([str(adapter), *map(str, arguments)], capture_output=True,
                         text=True, encoding="utf-8", errors="replace", timeout=timeout)
    if run.returncode:
        raise ValueError(f"{arguments[0]}: {run.stderr.strip()}")
    return run.stdout


def verify(adapter, request, routes, folder, name):
    input_path = folder / "request.tmp.json"
    output_path = folder / f"{name}.json"
    write_json(input_path, {**request, "initialSolution": routes})
    adapter_run(adapter, "eval", input_path, output_path)
    input_path.unlink()
    result = read(output_path)
    if result.get("unassigned") or score_of(result)[0]:
        failed = [item for item in result.get("constraints", []) if num(item["score"], "hard")]
        raise ValueError(f"{name} witness not feasible, hard constraints {failed}")
    return result


def raw_verify(adapter, request, choices, folder, matrix):
    return [verify(adapter, request, choice, folder, f"setup-{matrix}-{index}")
            for index, choice in enumerate(choices)]


def tighten(request, evidence, variant):
    problem = request["problem"]
    agent_rows = {index: [] for index in range(len(problem["agents"]))}
    ticket_rows = {index: [] for index in range(len(problem["tickets"]))}
    for result in evidence:
        for route in result["routes"]:
            agent_rows[num(route, "agent")].append(route)
            for stop in route["stops"]:
                ticket_rows[num(stop, "ticket")].append(stop)
    for index, agent in enumerate(problem["agents"]):
        rows = agent_rows[index]
        allowance = 3_600 if variant == "base" else 2_400
        end = max((num(route, "endTime") for route in rows), default=16 * 3600)
        agent["endTime"] = str(min(DAY_END, max(15 * 3600, end + allowance)))
        peaks = [max((int(row.get("peakLoad", [0, 0])[k]) for row in rows), default=0)
                 for k in range(2)]
        percent = 135 if variant == "base" else 115
        minimum = (350 + 100 * (index % 3), 1600 + 250 * (index % 3))
        agent["capacity"] = [str(max(limit, math.ceil(peak * percent / 100)))
                             for limit, peak in zip(minimum, peaks)]

    tight, window_minutes = [], []
    for index, ticket in enumerate(problem["tickets"]):
        starts = [num(row, "start") for row in ticket_rows[index]]
        early, late = min(starts), max(starts)
        if variant == "critical" and late - early <= 1800 and index % 7 == 0:
            lower, upper = max(0, early - 600), late + 360
            tight.append(ticket["id"])
        elif variant != "base" and late - early <= 2400 and index % 3 != 0:
            lower, upper = max(0, early - 600), max(late + 600, early + 1200)
            window_minutes.append((upper - lower) // 60)
        else:
            allowance = 3600 if variant == "base" else 1800
            lower, upper = max(0, early - allowance), late + allowance
        ticket["earliestStart"] = str(lower)
        ticket["latestStart"] = str(min(upper, DAY_END))
        ticket["latestEnd"] = str(min(upper + num(ticket, "duration"), DAY_END))
    return {"critical_ticket_ids": tight,
            "overlapping_width_tickets": sum(30 <= width <= 60 for width in window_minutes)}


def metrics(result):
    return {"score": score_of(result),
            "travel_seconds": sum(num(route, "travelTime") for route in result.get("routes", [])),
            "travel_metres": sum(num(route, "travelDistance") for route in result.get("routes", [])),
            "used_resources": len(result.get("routes", []))}


def archive(adapter, output, identifier, request, spec, witnesses=()):
    folder = output / "cases" / identifier
    folder.mkdir(parents=True)
    problem = request["problem"]
    problem["id"] = identifier
    request_path = folder / "request.pb"
    source = folder / "pack.tmp.json"
    write_json(source, request)
    adapter_run(adapter, "pack", source, request_path)
    source.unlink()
    evidence = {}
    for name, solution, setup_result in witnesses:
        routes_path = folder / f"{name}.routes.json"
        result_path = folder / f"{name}.oracle.json"
        write_json(routes_path, solution)
        adapter_run(adapter, "eval-routes", request_path, result_path, routes_path)
        result = read(result_path)
        if result.get("unassigned") or score_of(result)[0]:
            raise ValueError(f"frozen witness {identifier}/{name} violates delivery conditions")
        if setup_result and metrics(setup_result) != metrics(result):
            raise ValueError(f"frozen witness {identifier}/{name} differs from its pre-freeze evaluation")
        evidence[name] = metrics(result)
    if "improved" in evidence:
        earlier, better = evidence["regional"], evidence["improved"]
        if better["score"] <= earlier["score"]:
            raise ValueError(f"{identifier} has no verified quality improvement")
        evidence["travel_reduction_ratio"] = (
            (earlier["travel_seconds"] - better["travel_seconds"]) / earlier["travel_seconds"]
        )
    matrices = problem["matrices"]
    snapshots = problem.get("execution", {})
    business_count = len(problem["tickets"]) - sum(t.get("auxiliary", False)
                                                   for t in snapshots.get("tickets", []))
    if not 0 < len(problem["tickets"]) <= 1000 or len(problem["agents"]) > 200:
        raise ValueError(f"{identifier} is outside the city benchmark design size")
    record = {**spec, "id": identifier, "request": request_path.relative_to(output).as_posix(),
              "sha256": digest(request_path.read_bytes()), "matrix_sha256": digest(matrices),
              "business_tickets": business_count, "total_tickets": len(problem["tickets"]),
              "resources": len(problem["agents"]), "locations": len(problem["locations"]),
              "estimate_buffer": problem["estimateBuffer"],
              "unassigned_hard_weight": num(problem["weights"]["ticketUnassigned"], "hard"),
              "evidence": evidence}
    write_json(folder / "case.json", record)
    return record


def geometry_matrix(adapter, request, folder):
    cloned = copy.deepcopy(request)
    cloned["problem"].pop("matrices")
    source, output = folder / "geometry.input.json", folder / "geometry.ready.json"
    write_json(source, cloned)
    adapter_run(adapter, "freeze", source, output)
    matrix = read(output)["problem"]["matrices"]
    source.unlink()
    output.unlink()
    return matrix


def prepare_root(adapter, output, city, industry, roads, source, config, smoke):
    root = f"{city}-{industry}"
    scratch = output / "verification" / root
    scratch.mkdir(parents=True)
    seed = case_seed(config, city, industry)
    design = plan(root, roads, industry, seed, smoke)
    write_json(scratch / "point-table.json", design["table"])
    initial = design["request"]
    road_matrices = initial["problem"]["matrices"]
    geometry = geometry_matrix(adapter, initial, scratch) if industry == "cold" and not smoke else None
    record = {"city": city, "industry": industry, "root": root, "generation_seed": seed,
              "split": "holdout" if config["holdout"] == city else "development",
              "point_groups": sorted({point["group"] for point in design["table"]}),
              "base_count": len(roads.bases),
              "shared_tickets": design["shared_tickets"], "road_source": source}
    choices = design["original"], design["improved"]
    variants = ("combined",) if smoke else VARIANTS
    cases = []
    for variant in variants:
        request = copy.deepcopy(initial)
        if variant != "base":
            request["problem"]["precedences"].extend(design["combined_edges"])
        folder = scratch / variant
        folder.mkdir()
        road_refs = raw_verify(adapter, request, choices, folder, "road")
        paired = geometry is not None and variant != "critical"
        geo_refs = []
        if paired:
            request["problem"]["matrices"] = geometry
            geo_refs = raw_verify(adapter, request, choices, folder, "geometry")
            request["problem"]["matrices"] = road_matrices
        diagnostics = tighten(request, road_refs + geo_refs, variant)
        spec = {**record, **diagnostics, "variant": variant, "kind": "smoke" if smoke else "main",
                "matrix_source": "road"}
        evidence = [("regional", choices[0], road_refs[0])]
        improvement = score_of(road_refs[1]) > score_of(road_refs[0])
        if improvement:
            evidence.append(("improved", choices[1], road_refs[1]))
        elif not smoke and variant == "combined":
            raise ValueError(f"{root} has no verified quality improvement")
        cases.append(archive(adapter, output, f"{root}-{variant}", request, spec, evidence))
        if paired:
            request["problem"]["matrices"] = geometry
            geo_spec = {**spec, "kind": "geometry", "matrix_source": "geometry"}
            cases.append(archive(adapter, output, f"{root}-{variant}-geometry", request, geo_spec,
                                 [("regional", choices[0], geo_refs[0])]))
            request["problem"]["matrices"] = road_matrices
        if variant == "combined" and not smoke and city == "shanghai":
            control, proof = infeasible(request, industry)
            cases.append(archive(adapter, output, f"{root}-infeasible", control,
                                 {**spec, "variant": "infeasible", "kind": "control", "proof": proof}))
        if variant == "combined" and not smoke and EXECUTION_INDUSTRY.get(city) == industry:
            projected, snapshot = execution_snapshot(request, road_refs[1] if improvement else road_refs[0])
            cases.append(archive(adapter, output, f"{root}-in-transit", projected,
                                 {**spec, "variant": "in-transit", "kind": "execution",
                                  "projection": snapshot},
                                 [("remaining", projected["initialSolution"], None)]))
    return cases


def infeasible(request, industry):
    request = copy.deepcopy(request)
    problem = request["problem"]
    tickets = problem["tickets"]
    if industry == "retail":
        ticket = next(t for t in tickets if t["type"] == 1)
        largest = max(int(a["capacity"][1]) for a in problem["agents"])
        ticket["demand"][1] = str(largest + 1)
        proof = {"ticket_id": ticket["id"], "volume_l": largest + 1, "max_vehicle_volume_l": largest}
    elif industry == "cold":
        edge = problem["relatedPairs"][0]
        release, ticket = tickets[edge["first"]], tickets[edge["second"]]
        release["earliestStart"] = str(num(ticket, "latestStart") - num(release, "duration") + 1)
        proof = {"predecessor_id": release["id"], "ticket_id": ticket["id"],
                 "earliest_predecessor_end": num(ticket, "latestStart") + 1,
                 "latest_start": num(ticket, "latestStart")}
    elif industry == "maintenance":
        ticket = next(t for t in tickets if t["skillsRequired"][0] == "repair")
        earliest = min(num(agent, "startTime") for agent in problem["agents"] if "repair" in agent["skills"])
        ticket.update({"earliestStart": "0", "latestStart": str(earliest - 60)})
        proof = {"ticket_id": ticket["id"], "earliest_technician_departure": earliest, "latest_start": earliest - 60}
    else:
        pair = problem["relatedPairs"][0]
        first, second = tickets[pair["first"]], tickets[pair["second"]]
        for agent in problem["agents"]:
            agent["skills"].append("team-a" if int(agent["id"][1:]) % 2 == 0 else "team-b")
        first["skillsRequired"].append("team-a")
        second["skillsRequired"].append("team-b")
        proof = {"same_vehicle_tickets": [first["id"], second["id"]],
                 "required_disjoint_skills": ["team-a", "team-b"]}
    return request, {**proof, "minimum_business_unassigned_without_other_hard": 1}


def execution_snapshot(request, reference):
    request = copy.deepcopy(request)
    problem = request["problem"]
    original = problem["tickets"]
    # Advance the synthetic execution to a moment with observed work on multiple routes.
    finishes = sorted(num(stop, "end") for route in reference["routes"] for stop in route["stops"])
    at = finishes[len(finishes) // 4]
    passed, remaining, executed, rules, routes = {}, [], [], [], []
    mapping = {}
    for route in reference["routes"]:
        owner = num(route, "agent")
        agent = problem["agents"][owner]
        past = [stop for stop in route["stops"] if num(stop, "start") < at]
        future = [stop for stop in route["stops"] if num(stop, "start") >= at]
        held = [0, 0]
        delivered = [0, 0]
        for stop in past:
            ticket = original[num(stop, "ticket")]
            passed[num(stop, "ticket")] = (owner, num(stop, "end"))
            if ticket["type"] in (1, 2):
                target = delivered if ticket["type"] == 1 else held
                for dimension, demand in enumerate(ticket["demand"]):
                    target[dimension] += int(demand)
        for stop in future:
            ticket = original[num(stop, "ticket")]
            if ticket["type"] == 1:
                for dimension, demand in enumerate(ticket["demand"]):
                    held[dimension] += int(demand)
        end_location = agent["endLocation"]
        new_route = []
        if future:
            first = future[0]
            if num(agent, "startTime") < at:
                agent["startLocation"] = original[num(first, "ticket")]["location"]
                agent["startTime"] = str(max(at, num(first, "arrival")))
            for position, stop in enumerate(future):
                old_index = num(stop, "ticket")
                new_index = len(remaining)
                mapping[old_index] = new_index
                ticket = original[old_index]
                ticket["originalAgent"] = owner
                rule = {"ticket": new_index, "originalPosition": position,
                        "originalStart": str(num(stop, "start"))}
                if ticket["type"] == 1:
                    rule["onlyAgent"] = owner
                if position == 0 and past:
                    ticket["pinned"] = True
                    rule.update({"committedEarliest": str(num(stop, "start")),
                                 "committedLatest": str(num(stop, "start") + 60)})
                rules.append(rule)
                remaining.append(ticket)
                new_route.append(new_index)
            routes.append({"agent": owner, "tickets": new_route})
        else:
            agent.update({"startLocation": end_location,
                          "startTime": str(max(at, num(route, "endTime")))})
        executed.append({"agent": owner, "initialLoad": {"values": list(map(str, held))},
                         "completedTickets": sum(num(stop, "end") <= at for stop in past),
                         "delivered": list(map(str, delivered)), "fixedCostPaid": True,
                         "mustReturn": True,
                         "lockedPrefix": new_route[:1] if new_route and past else []})
    assigned_agents = {num(route, "agent") for route in reference["routes"]}
    for index, agent in enumerate(problem["agents"]):
        if index not in assigned_agents:
            agent["startTime"] = str(max(at, num(agent, "startTime")))
            executed.append({"agent": index, "initialLoad": {"values": ["0", "0"]}})

    past_dependencies = []
    for name in ("precedences", "relatedPairs"):
        kept = []
        for edge in problem[name]:
            first, second = edge["first"], edge["second"]
            if first in mapping and second in mapping:
                kept.append({"first": mapping[first], "second": mapping[second]})
            elif first in passed and second in mapping:
                owner, ended = passed[first]
                relation = {"afterFinish": True} if name == "precedences" else {"related": True}
                past_dependencies.append({"ticket": mapping[second], "agent": owner,
                                          "finishedAt": str(ended), **relation})
            elif second in passed and first in mapping and name == "relatedPairs":
                owner, ended = passed[second]
                past_dependencies.append({"ticket": mapping[first], "agent": owner,
                                          "finishedAt": str(ended), "related": True})
        problem[name] = kept
    problem["tickets"] = remaining
    problem["weights"]["minimizeTicketChanging"] = {"soft": "100"}
    problem["weights"]["minimizeVisitOrderChanging"] = {"soft": "10"}
    problem["weights"]["minimizeServiceTimeChanging"] = {"soft": "1"}
    problem["execution"] = {"routes": executed, "tickets": rules, "pastDependencies": past_dependencies}
    request["initialSolution"] = {"routes": routes}
    return request, {"source": "synthetic route-history projection", "at": at,
                     "completed_boundaries": len(passed), "past_dependencies": len(past_dependencies),
                     "locked_routes": sum(bool(route.get("lockedPrefix")) for route in executed)}


def prepare(args):
    config = read(args.config)
    args.output.mkdir(parents=True)
    archived_adapter = args.output / args.adapter.name
    shutil.copy2(args.adapter, archived_adapter)
    source_files = [CONFIG, Path(__file__), Path(__file__).with_name("city_industry_cases.py"),
                    ROOT / "crates/vrp-cli/src/bin/bench_adapter.rs",
                    ROOT / "crates/vrp-geo/examples/city_industry_points.rs"]
    write_json(args.output / "configuration.json", config)
    cities = args.cities or (["shanghai"] if args.smoke else list(config["cities"]))
    cases, issues = [], []
    for city in cities:
        directory = args.roads / city
        try:
            source = read(directory / "points.json")
            roads = CityRoads(source.pop("locations"), (directory / "roads.u32le").read_bytes(),
                              config["cities"][city]["bases"], args.smoke)
        except (OSError, KeyError, ValueError) as error:
            issues.append({"city": city, "industry": "all", "error": str(error)})
            print(f"{city}: {error}", flush=True)
            continue
        for industry in PROFILES:
            try:
                rows = prepare_root(archived_adapter, args.output, city, industry, roads, source, config, args.smoke)
            except (ValueError, subprocess.TimeoutExpired) as error:
                issues.append({"city": city, "industry": industry, "error": str(error)})
                print(f"{city}/{industry}: {error}", flush=True)
                continue
            cases.extend(rows)
            print(f"{city}/{industry}: {len(rows)} frozen requests", flush=True)
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    manifest = {"created_utc": datetime.now(timezone.utc).isoformat(), "engine_revision": revision,
                "adapter": archived_adapter.name, "adapter_sha256": digest(archived_adapter.read_bytes()),
                "config_sha256": digest(config),
                "source_sha256": {path.relative_to(ROOT).as_posix(): digest(path.read_bytes())
                                  for path in source_files},
                "platform": platform.platform(), "processor": platform.processor(),
                "cases": cases, "issues": issues, "planned_main": 0 if args.smoke else 4 * len(cities) * 3,
                "search_seeds": config["search_seeds"], "budgets_ms": config["budgets_ms"]}
    write_json(args.output / "manifest.json", manifest)
    return not issues


def run_case(adapter, directory, case, budget, seed, reserve, strategy, repeat=False):
    destination = directory / "runs" / case["id"] / f"{budget}ms-s{seed}-strategy{strategy}"
    destination.mkdir(parents=True, exist_ok=True)
    request_path = directory / case["request"]
    if digest(request_path.read_bytes()) != case["sha256"]:
        raise ValueError(f"frozen request changed: {case['id']}")
    record = destination / "record.json"
    if record.exists():
        previous = read(record)
        if previous["reserve_ms"] != reserve:
            raise ValueError(f"the recorded reserve differs for {case['id']}, {budget}ms, seed {seed}")
        recorded_result = destination / previous["attempt"] / "result.pb"
        if ("result_sha256" in previous
                and digest(recorded_result.read_bytes()) != previous["result_sha256"]):
            raise ValueError(f"archived result changed: {recorded_result}")
        if not repeat:
            return previous
        previous_record = destination / previous["attempt"] / "record.json"
        if not previous_record.exists():
            write_json(previous_record, previous)
    # Retain interrupted attempts. The terminal record is published only after a complete run.
    attempt = destination / f"attempt-{len(list(destination.glob('attempt-*'))) + 1:03}"
    attempt.mkdir()
    result_path = attempt / "result.pb"
    detail = {"status": "process_error", "delivered": False}
    try:
        output = adapter_run(adapter, "deadline", request_path, result_path, budget, reserve, seed,
                             strategy, timeout=budget / 1000 + 30)
        result = [line for line in output.splitlines() if line.startswith('{"')]
        detail = next(row for row in map(json.loads, result) if row.get("event") == "deadline")
    except (ValueError, subprocess.TimeoutExpired, StopIteration) as error:
        detail["error"] = str(error)
    if result_path.exists():
        detail["result_sha256"] = digest(result_path.read_bytes())
    if case["kind"] == "control":
        proof = case["proof"]
        minimum = proof.get("minimum_business_unassigned_without_other_hard",
                            proof.get("minimum_business_unassigned_at_zero_hard"))
        expected_unassigned_hard = -case.get("unassigned_hard_weight", 0) * detail.get("business_unassigned", 0)
        detail["control_passed"] = (detail.get("oracle_verified", False)
                                    and detail.get("request_ms", math.inf) <= budget
                                    and num(detail["score"], "hard") == expected_unassigned_hard
                                    and detail.get("other_hard", 0) == 0
                                    and detail["business_unassigned"] >= minimum)
    detail.update({"case": case["id"], "budget_ms": budget, "seed": seed, "reserve_ms": reserve,
                   "kind": case["kind"], "attempt": attempt.name})
    detail["strategy"] = ("SEARCH_STRATEGY_NEAREST", "SEARCH_STRATEGY_BASELINE")[strategy]
    write_json(attempt / "record.json", detail)
    write_json(record, detail)
    return detail


def run(args):
    manifest = read(args.directory / "manifest.json")
    adapter = args.adapter or (args.directory / manifest["adapter"] if "adapter" in manifest else DEFAULT_ADAPTER)
    if digest(adapter.read_bytes()) != manifest["adapter_sha256"]:
        raise ValueError("benchmark adapter differs from the frozen campaign")
    budgets = args.budgets or manifest["budgets_ms"]
    seeds = args.seeds or manifest["search_seeds"]
    selected = [case for case in manifest["cases"] if not args.cases or case["id"] in args.cases]
    if not selected or (args.cases and set(args.cases) - {case["id"] for case in selected}):
        raise ValueError("no frozen case matches at least one requested case ID")
    for case in selected:
        for budget in budgets:
            for seed in seeds:
                row = run_case(adapter, args.directory, case, budget, seed, args.reserve_ms,
                               args.strategy, args.repeat)
                print(f"{case['id']} {budget}ms seed={seed} {row['status']}", flush=True)
    return True


def report(args):
    manifest = read(args.directory / "manifest.json")
    cases = manifest["cases"]
    planned = manifest["planned_main"]
    rows = [read(path) for path in (args.directory / "runs").glob("*/*/record.json")]
    summary = {"frozen": dict(Counter(case["kind"] for case in cases)),
               "executed": len(rows), "status": dict(Counter(row["status"] for row in rows)),
               "issues": manifest["issues"], "main": [],
               "unassigned_hard_weights": sorted({case.get("unassigned_hard_weight", 0) for case in cases}),
               "controls": {"executed": sum(row["kind"] == "control" for row in rows),
                            "passed": sum(row.get("control_passed", False) for row in rows)},
               "headroom": {case["id"]: case["evidence"].get("travel_reduction_ratio")
                            for case in cases if case["kind"] == "main" and case["variant"] == "combined"}}
    for budget in manifest["budgets_ms"]:
        subset = [row for row in rows if row["budget_ms"] == budget and row["kind"] == "main"
                  and row["seed"] in manifest["search_seeds"]
                  and row.get("strategy", "SEARCH_STRATEGY_NEAREST") == "SEARCH_STRATEGY_NEAREST"]
        times = sorted(row["request_ms"] for row in subset if "request_ms" in row)
        summary["main"].append({"budget_ms": budget, "planned": planned * len(manifest["search_seeds"]),
                                "executed": len(subset), "delivered": sum(row["delivered"] for row in subset),
                                "median_request_ms": statistics.median(times) if times else None,
                                "p95_request_ms": times[math.ceil(len(times) * .95) - 1] if times else None})
    diagnostic_pairs = {(row["case"], row["seed"]) for row in rows if row["kind"] == "main"
                        and (row["budget_ms"] not in manifest["budgets_ms"]
                             or row["strategy"] == "SEARCH_STRATEGY_BASELINE")}
    fields = ("case", "seed", "strategy", "budget_ms", "status", "business_unassigned",
              "unassigned_hard", "other_hard")
    summary["diagnostics"] = [{key: row.get(key) for key in fields} for row in
                              sorted(rows, key=lambda row: (row["case"], row["budget_ms"], row["strategy"]))
                              if (row["case"], row["seed"]) in diagnostic_pairs]
    tail = sorted(row["post_search_ms"] for row in rows if "post_search_ms" in row)
    if tail:
        summary["post_search_p95_ms"] = math.ceil(tail[math.ceil(len(tail) * .95) - 1])
    replay = args.directory / "service-replay/summary.json"
    if replay.exists():
        summary["service_adoption"] = read(replay)["runs"]
    write_json(args.directory / "report.json", summary)
    write_report(args.directory, manifest, summary, rows)
    print(json.dumps(summary, ensure_ascii=True, indent=2))
    return True


def write_report(directory, manifest, summary, rows):
    kinds = summary["frozen"]
    cases = {case["id"]: case for case in manifest["cases"]}
    text = [
        "# 市域调度评测", "",
        f"冻结 {len(cases)} 份请求，实际记录 {len(rows)} 次求解。源码基线为 `{manifest['engine_revision']}`。"
        "精确二进制、输入及数据源指纹见 manifest.json。", "",
    ]
    if summary["unassigned_hard_weights"] == [1]:
        text.extend(["每张未派业务单扣 1 hard。逐次记录包含未派罚分和其他 hard 罚分。", ""])
    text.extend([
        "| 冻结类型 | 数量 |", "| --- | ---: |",
        *[f"| {name} | {count} |" for name, count in kinds.items()], "",
        "## 主评测", "",
        "| 截止时间 | 计划次数 | 实跑 | 按时交付 | 墙钟中位数 | 墙钟 P95 |",
        "| ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    for item in summary["main"]:
        duration = [f"{item[key]:.2f} ms" if item[key] is not None else "—"
                    for key in ("median_request_ms", "p95_request_ms")]
        text.append(f"| {item['budget_ms']} ms | {item['planned']} | {item['executed']} | "
                    f"{item['delivered']} | {duration[0]} | {duration[1]} |")
    text.extend(["", f"不可行控制通过 {summary['controls']['passed']}/{summary['controls']['executed']}。",
                 "", "## 组合版可行改进的证据", "",
                 "| 场景 | 业务单 | 资源 | 已验真的行驶时间降低 |",
                 "| --- | ---: | ---: | ---: |"])
    for identifier, reduction in summary["headroom"].items():
        case = cases[identifier]
        amount = f"{reduction:.1%}" if reduction is not None else "—"
        text.append(f"| {identifier} | {case['business_tickets']} | {case['resources']} | {amount} |")
    text.extend(["", "## 终态分布", "",
                 *[f"- {name} × {count}" for name, count in summary["status"].items()]])
    if summary["diagnostics"]:
        text.extend(["", "## 代表用例诊断", "",
                     "| 用例 | 预算 | 搜索 | 未派业务单 | 未派 hard | 其他 hard | 终态 |",
                     "| --- | ---: | --- | ---: | ---: | ---: | --- |"])
        for row in summary["diagnostics"]:
            fields = (row["case"], row["budget_ms"], row["strategy"].removeprefix("SEARCH_STRATEGY_"),
                      row["business_unassigned"], row["unassigned_hard"], row["other_hard"], row["status"])
            text.append("| " + " | ".join("—" if value is None else str(value) for value in fields) + " |")
    if summary.get("service_adoption"):
        text.extend(["", "## 原生服务回放", ""])
        for row in summary["service_adoption"]:
            text.append(f"- {row['id']} · {row.get('status', row.get('error'))}")
    if manifest["issues"]:
        text.extend(["", "## 冻结异常", "",
                     *[f"- {issue['city']}/{issue['industry']} · {issue['error']}" for issue in manifest["issues"]]])
    text.extend(["", "## 复跑", "", "```powershell",
                 f"python benchmarks/city_industry.py report {directory.as_posix()}"])
    reserves = sorted({row["reserve_ms"] for row in rows if row["kind"] == "main"})
    if len(reserves) == 1:
        text.append(f"python benchmarks/city_industry.py run {directory.as_posix()} --reserve-ms {reserves[0]}")
    text.extend(["```", ""])
    (directory / "report.md").write_text("\n".join(text), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare_parser = commands.add_parser("prepare")
    prepare_parser.add_argument("--output", type=Path, required=True)
    prepare_parser.add_argument("--config", type=Path, default=CONFIG)
    prepare_parser.add_argument("--roads", type=Path, default=CORPUS / "roads")
    prepare_parser.add_argument("--cities", nargs="+")
    prepare_parser.add_argument("--smoke", action="store_true")
    prepare_parser.add_argument("--adapter", type=Path, default=DEFAULT_ADAPTER)
    run_parser = commands.add_parser("run")
    run_parser.add_argument("directory", type=Path)
    run_parser.add_argument("--adapter", type=Path)
    run_parser.add_argument("--reserve-ms", type=int, required=True)
    run_parser.add_argument("--cases", nargs="+")
    run_parser.add_argument("--budgets", nargs="+", type=int)
    run_parser.add_argument("--seeds", nargs="+", type=int)
    run_parser.add_argument("--strategy", type=int, choices=(0, 1), default=0)
    run_parser.add_argument("--repeat", action="store_true")
    report_parser = commands.add_parser("report")
    report_parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    return 0 if {"prepare": prepare, "run": run, "report": report}[args.command](args) else 1


if __name__ == "__main__":
    raise SystemExit(main())
