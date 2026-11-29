"""Exercise native versioned adoption on isolated REPLAY operations."""
import argparse
import json
import socket
import subprocess
from pathlib import Path
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from city_industry import DEFAULT_ADAPTER, EXECUTION_INDUSTRY, ROOT, adapter_run
from generate import digest, write_json
from run import read
from validate import num, score_of


LOCAL_HTTP = build_opener(ProxyHandler({}))


def api(base, endpoint, body=None, binary=False, status=200):
    request = Request(base + endpoint, data=None if body is None else json.dumps(body).encode(),
                      headers={"Content-Type": "application/json",
                               "Accept": "application/protobuf" if binary else "application/json"})
    try:
        with LOCAL_HTTP.open(request, timeout=45) as response:
            actual_status, content = response.status, response.read()
    except HTTPError as error:
        actual_status, content = error.code, error.read()
    if (actual_status != status and not (status == 200 and 200 <= actual_status < 300)):
        raise ValueError(f"{endpoint}: {actual_status} {content.decode(errors='replace')}")
    return content if binary else json.loads(content)


def wait_result(base, job_id):
    for _ in range(1_200):
        job = api(base, f"/v1/jobs/{job_id}")
        if job.get("hasResult"):
            return job
        if job.get("state") in {"JOB_STATE_FAILED", "JOB_STATE_CANCELLED"}:
            raise ValueError(f"replan did not return a solution: {job.get('error')}")
        sleep(.05)
    raise ValueError("timed out waiting for native replan")


def replay(base, directory, case, adapter, stale):
    identifier = case["id"] + ("-stale" if stale else "-current")
    folder = directory / identifier
    folder.mkdir()
    request_path = folder / "business.json"
    adapter_run(adapter, "freeze", directory.parent / case["request"], request_path)
    request = read(request_path)
    native_folder = (directory.parent / case["request"]).parent
    original = read(native_folder / "regional.oracle.json")
    request["initialSolution"] = original["solution"]
    problem = request["problem"]
    agents, tickets, locations = (problem[key] for key in ("agents", "tickets", "locations"))
    depot_indices = {agent["depotId"]: num(agent, "startLocation") for agent in agents}
    for agent in agents:
        agent["depotId"] = locations[num(agent, "startLocation")]["id"]
        agent["resourceId"] = f"{identifier}-{agent['id']}"
    for ticket in tickets:
        if ticket.get("depotId"):
            ticket["depotId"] = locations[depot_indices[ticket["depotId"]]]["id"]
    loads = []
    for route in original["solution"]["routes"]:
        owner = agents[num(route, "agent")]
        for index in route["tickets"]:
            ticket = tickets[index]
            if ticket.get("type") == "TICKET_TYPE_DELIVERY":
                ticket["depotId"] = owner["depotId"]
                loads.append({"ticketId": ticket["id"], "toAgentId": owner["id"],
                              "locationId": owner["depotId"]})
    write_json(request_path, request)
    saved = api(base, "/v1/scenarios", {"scenarioId": identifier, "name": identifier,
                                      "request": request, "expectedVersion": "0"})
    policy = {"clock": "EXECUTION_CLOCK_REPLAY", "autoReplan": False, "autoAdopt": False}
    op_url = f"/v1/operations/{identifier}"
    at = min(num(agent, "startTime") for agent in agents)
    op = api(base, "/v1/operations/start", {
        "scenario": {"scenarioId": identifier, "version": saved["version"]}, "policy": policy,
        "at": str(at), "actor": "city-industry-replay",
    })
    events = []

    def event(event_id, at, **fields):
        nonlocal op
        body = {"scenarioId": identifier, "expectedRevision": op["revision"],
                "eventId": event_id, "at": str(at), "actor": "city-industry-replay", **fields}
        op = api(base, op_url + "/events", body)
        events.append(body)

    event("confirm-initial-load", at, cargo=loads)
    prerequisites = {num(pair, "second") for pair in problem.get("precedences", [])}
    successors = {num(pair, "first") for pair in problem.get("precedences", [])}
    eligible = [row for row in original["routes"] if len(row["stops"]) > 1
                and num(row["stops"][0], "ticket") not in prerequisites]
    route = min(eligible, key=lambda row: (
        num(row["stops"][0], "ticket") not in successors, num(row["stops"][0], "end")
    ))
    owner = agents[num(route, "agent")]
    first, next_stop = route["stops"][:2]
    ticket_id = tickets[num(first, "ticket")]["id"]
    for phase, timestamp in [
        ("EN_ROUTE", num(owner, "startTime")), ("ARRIVED", num(first, "arrival")),
        ("SERVING", num(first, "start")), ("COMPLETED", num(first, "end")),
    ]:
        event(f"first-stop-{phase.lower()}", timestamp,
              tickets=[{"ticketId": ticket_id, "agentId": owner["id"],
                        "phase": f"TICKET_PHASE_{phase}"}])
    next_ticket = tickets[num(next_stop, "ticket")]
    op = api(base, op_url + "/configure", {
        "scenarioId": identifier, "expectedRevision": op["revision"], "policy": policy,
        "routeCommitments": [{"agentId": owner["id"], "prefix": [next_ticket["id"]]}],
        "timeCommitments": [{"ticketId": next_ticket["id"], "agentId": owner["id"],
                             "earliest": op["at"], "latest": next_ticket["latestStart"]}],
        "actor": "city-industry-replay",
    })
    write_json(folder / "decision.json", op)
    submitted = monotonic()
    job = api(base, op_url + "/replan", {"scenarioId": identifier, "expectedRevision": op["revision"],
                                        "options": {"timeLimitMs": "1000", "threads": 1, "seed": "271"}})
    job = wait_result(base, job["id"])
    returned = monotonic()
    frozen = api(base, f"/v1/jobs/{job['id']}/request", binary=True)
    (folder / "request.pb").write_bytes(frozen)
    result = api(base, f"/v1/jobs/{job['id']}/result")
    write_json(folder / "result.json", result)
    if any(result.get("unassigned", [])) or score_of(result)[0]:
        raise ValueError(f"native candidate not fully feasible, {score_of(result)}, "
                         f"{len(result.get('unassigned', []))} unassigned")
    op = api(base, op_url)
    if stale:
        other = next(agent for agent in agents if agent["id"] != owner["id"])
        event("resource-unavailable", num(op, "at") + 1,
              vehicles=[{"agentId": other["id"], "phase": "VEHICLE_PHASE_UNAVAILABLE"}])
        if num(op, "executionVersion") <= num(job["executionBasis"], "executionVersion"):
            raise ValueError("execution event did not invalidate the candidate basis")
    request_adopt = {"scenarioId": identifier, "expectedRevision": op["revision"], "jobId": job["id"],
                     "expectedPlanVersion": op.get("plan", {}).get("version", "0"),
                     "acceptBusinessViolations": False, "actor": "city-industry-replay"}
    write_json(folder / "before-adopt.json", op)
    write_json(folder / "events.json", events)
    adopting = monotonic()
    response = api(base, op_url + "/adopt", request_adopt, status=409 if stale else 200)
    finished = monotonic()
    current = api(base, op_url)
    if stale:
        if "stale" not in json.dumps(response).lower() or current.get("plan") != op.get("plan"):
            raise ValueError("expected stale rejection with no publication")
    elif current.get("plan", {}).get("jobId") != job["id"]:
        raise ValueError("the native candidate was not published")
    write_json(folder / "adoption.json", {
        "case": case["id"], "job": job, "request_sha256": digest(frozen), "request": request_adopt,
        "response": response, "after": current, "completed_ticket": ticket_id,
        "locked_ticket": next_ticket["id"], "confirmed_loaded": len(loads),
        "candidate_ms": (returned - submitted) * 1000, "adopt_started_ms": (adopting - submitted) * 1000,
        "adopt_returned_ms": (finished - submitted) * 1000,
    })


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--server", type=Path, default=ROOT / "target/release/vrp-server.exe")
    parser.add_argument("--cities", nargs="+", default=list(EXECUTION_INDUSTRY))
    args = parser.parse_args()
    manifest = read(args.directory / "manifest.json")
    adapter = args.directory / manifest["adapter"] if "adapter" in manifest else DEFAULT_ADAPTER
    directory = args.directory / "service-replay"
    directory.mkdir()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    address = f"127.0.0.1:{port}"
    base = f"http://{address}"
    results = []
    with (directory / "server.log").open("wb") as log, subprocess.Popen(
        [str(args.server), "--bind", address, "--data-dir", str(directory / "service-data")],
        stdout=log, stderr=subprocess.STDOUT,
    ) as server:
        try:
            for _ in range(120):
                try:
                    api(base, "/healthz")
                    break
                except (ValueError, URLError):
                    if server.poll() is not None:
                        raise ValueError("the isolated server stopped before startup")
                    sleep(.25)
            else:
                raise ValueError("the isolated server did not become ready")
            for city in args.cities:
                identifier = f"{city}-{EXECUTION_INDUSTRY[city]}-base"
                case = next(c for c in manifest["cases"] if c["id"] == identifier)
                for stale in (False, True):
                    try:
                        replay(base, directory, case, adapter, stale)
                        status = "stale_rejected" if stale else "published"
                        results.append({"id": identifier, "status": status})
                    except (ValueError, URLError) as error:
                        status = str(error)
                        results.append({"id": identifier, "stale": stale, "error": status})
                    print(f"{identifier}: {status}", flush=True)
        finally:
            if server.poll() is None:
                server.terminate()
    write_json(directory / "summary.json", {"server_sha256": digest(args.server.read_bytes()), "runs": results})
    return int(any("error" in row for row in results))


if __name__ == "__main__":
    raise SystemExit(main())
