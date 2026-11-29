"""Construct city-scale native requests and explicit feasible route witnesses."""
from array import array
from collections import Counter
import base64
import random
import sys

from generate import WEIGHTS, digest


PROFILES = {
    # (work groups, resources by role) for the city campaign and the small pilot.
    "retail": ((720, {"retail": 100}), (32, {"retail": 8})),
    "cold": ((120, {"inspect": 12, "prepare": 12, "cold": 76}),
             (6, {"inspect": 2, "prepare": 2, "cold": 4})),
    "maintenance": ((200, {"inspect": 40, "parts": 32, "repair": 48}),
                    (10, {"inspect": 4, "parts": 2, "repair": 4})),
    "appliance": ((280, {"appliance": 88}), (12, {"appliance": 8})),
}
HARD = (
    "agentCapacity", "agentSkillsAccordWithTicketSkills",
    "agentQualificationLevelsMatchTicket", "refTicketAfterDepTicket",
    "serviceFinishedAfterMaxEndTime", "ticketStartServiceTimeMatchExpected",
    "relationTicketsSameAgent", "sameDepo", "unreachableLeg", "agentShiftOvertime",
    "executionConsistency", "ticketUnassigned",
)
DAY_END = 86_399


class CityRoads:
    def __init__(self, points, entries, base_names, smoke):
        self.points = points
        self.entries = array("I")
        self.entries.frombytes(entries)
        if sys.byteorder == "big":
            self.entries.byteswap()
        self.size = len(points)
        if len(self.entries) != 2 * self.size ** 2:
            raise ValueError("road cache size differs from its point table")
        self.groups = sorted({point["group"] for point in points})
        if smoke:
            # Select two neighboring depots across a covered portion of the city.
            pairs = [(a, b) for a in base_names for b in base_names if a < b]
            base_names = min(pairs, key=lambda pair: self.round_trip(*map(self.center, pair)))
            self.groups = list(base_names)
        # A successful round trip to the same road point puts stops in one directed component.
        hub = max(range(self.size), key=lambda p: sum(
            self.round_trip(p, q) < 0xfffffffe for q in range(self.size)
        ))
        self.by_group = {group: [] for group in self.groups}
        for slot, point in enumerate(points):
            group = point["group"]
            if group in self.by_group and self.round_trip(hub, slot) < 0xfffffffe:
                self.by_group[group].append(slot)
        if not all(self.by_group.values()):
            raise ValueError("a selected group has no bidirectionally connected road stop")
        self.bases = {name: self.by_group[name][0] for name in base_names}

    def center(self, group):
        return next(i for i, point in enumerate(self.points) if point["group"] == group)

    def seconds(self, first, second):
        return self.entries[(first * self.size + second) * 2]

    def round_trip(self, first, second):
        return self.seconds(first, second) + self.seconds(second, first)

    def freeze(self, problem, agents, tickets):
        positions = sorted({a[key] for a in agents for key in ("startLocation", "endLocation")}
                           | {t["location"] for t in tickets})
        remap = {source: target for target, source in enumerate(positions)}
        locations = []
        for index, source in enumerate(positions):
            point = self.points[source]
            locations.append({"id": f"L{index:04}", "lng": point["lng"], "lat": point["lat"]})
        durations, distances = array("I"), array("I")
        for first in positions:
            for second in positions:
                index = (first * self.size + second) * 2
                durations.append(self.entries[index])
                distances.append(self.entries[index + 1])
        if any(t >= 0xfffffffe for t in durations):
            raise ValueError("unknown road edge inside selected directed component")
        if sys.byteorder == "big":
            durations.byteswap()
            distances.byteswap()
        problem["locations"] = locations
        problem["matrices"] = [{
            "profile": "osm-car-model",
            "durations": base64.b64encode(durations).decode(),
            "distances": base64.b64encode(distances).decode(),
            "sources": base64.b64encode(bytes([2]) * len(durations)).decode(),
        }]
        for agent in agents:
            for key in ("startLocation", "endLocation"):
                agent[key] = remap[agent[key]]
        for ticket in tickets:
            ticket["location"] = remap[ticket["location"]]
        return [{"id": location["id"], **self.points[index]}
                for location, index in zip(locations, positions)]


class Builder:
    def __init__(self, identifier, roads, work_counts, profiles, seed):
        self.roads = roads
        self.rng = random.Random(seed)
        weights = {name: {} for name in WEIGHTS}
        weights.update({name: {"hard": "1"} for name in HARD})
        weights["balanceAgentLoading"] = {"medium": "1"}
        weights["minimizeTravelTime"] = {"soft": "1"}
        weights["minimizeAgentFixedCost"] = {"soft": "20"}
        self.problem = {
            "id": identifier,
            "horizon": {"startLocal": "2026-11-24T00:00:00", "timezone": "Asia/Shanghai"},
            "capacityDimensions": [
                {"name": "weight", "unit": "kg", "penaltyUnit": "1"},
                {"name": "volume", "unit": "L", "penaltyUnit": "1"},
            ],
            "weights": weights,
            "estimateBuffer": {"modelPermille": 100, "fallbackPermille": 100},
            "agents": [], "tickets": [], "precedences": [], "relatedPairs": [],
        }
        self.agents = self.problem["agents"]
        self.tickets = self.problem["tickets"]
        self.bundles = []
        self.alternatives = []
        self.roles = {}
        self.primary = {}
        self.shared = 0
        self.extra_edges = []
        for group in roads.groups:
            point = roads.by_group[group][0]
            order = sorted(roads.bases, key=lambda base: roads.round_trip(point, roads.bases[base]))
            self.primary[group] = group if group in roads.bases else order[0]
            others = [base for base in order if base != self.primary[group]]
            secondary = others[0]
            if roads.round_trip(point, roads.bases[secondary]) <= 6_600:
                self.alternatives.append((group, self.primary[group], secondary))
        loads = Counter()
        for group, count in work_counts.items():
            loads[self.primary[group]] += count
        for role, total in profiles.items():
            # Allocate the role to each base first, then distribute seats by local work.
            counts = dict.fromkeys(roads.bases, 1)
            if total < len(counts):
                raise ValueError("each selected base needs all template roles")
            for _ in range(total - len(counts)):
                base = max(counts, key=lambda key: loads[key] / (counts[key] + 1))
                counts[base] += 1
            for base, count in counts.items():
                for slot in range(count):
                    self.agent(role, base, slot, count)

    def agent(self, role, base, slot, count):
        index = len(self.agents)
        grade = 2 if slot == 0 or (count >= 4 and slot % 4 == 0) else 1
        self.roles.setdefault((role, base), []).append(index)
        self.bundles.append([])
        location = self.roads.bases[base]
        self.agents.append({
            "id": f"A{index:03}", "resourceId": f"R{index:03}",
            "startLocation": location, "endLocation": location,
            "startTime": str(7 * 3600 + (15 + 15 * (slot % 3)) * 60), "endTime": str(DAY_END),
            "capacity": ["12000", "40000"], "fixedCost": str(1 + slot % 3),
            "skills": [role, *[f"area-{group}" for group, first, second in self.alternatives
                              if base in (first, second)]],
            "qualificationLevels": {role: grade}, "depotId": base,
        })

    def owner(self, role, base, grade=1, excluded=None):
        agents = self.roles[(role, base)]
        return min((a for a in agents if a != excluded and self.agents[a]["qualificationLevels"][role] >= grade),
                   key=lambda a: (sum(len(stops) for _, stops in self.bundles[a]), a), default=None)

    def ticket(self, location, role, base, shared, kind, minutes, demand=(0, 0), grade=1):
        index = len(self.tickets)
        skills = [role] if shared is None else [role, f"area-{shared}"]
        self.tickets.append({
            "id": f"T{index:04}", "location": location, "type": kind, "duration": str(minutes * 60),
            "earliestStart": "0", "latestStart": str(DAY_END), "latestEnd": str(DAY_END),
            "demand": list(map(str, demand)), "skillsRequired": skills,
            "depotId": base if shared is None else "",
            "qualificationRequired": {role: grade},
        })
        self.shared += shared is not None
        return index

    def slot(self, owner, phase, *tickets):
        if owner is None:
            raise ValueError("template has no qualified reference owner")
        self.bundles[owner].append((phase, list(tickets)))

    def link(self, first, second, *, same=False, extra=False):
        edge = {"first": first, "second": second}
        (self.extra_edges if extra else self.problem["precedences"]).append(edge)
        if same:
            self.problem["relatedPairs"].append(edge)

    def retail(self, counter, base, shared, locations):
        [point] = locations
        demand = self.rng.randint(45, 140), self.rng.randint(220, 580)
        deliver = self.ticket(point, "retail", base, shared, 1, self.rng.randint(8, 13), demand)
        owner = self.owner("retail", base)
        if counter % 4 == 0:
            pickup = self.ticket(point, "retail", base, shared, 2, 5,
                                 (self.rng.randint(18, 45), self.rng.randint(130, 350)))
            self.link(deliver, pickup, same=True)
            self.slot(owner, 0, deliver, pickup)
        else:
            self.slot(owner, 0, deliver)

    def cold(self, counter, base, shared, locations):
        depot = self.roads.bases[base]
        inspect = self.ticket(depot, "inspect", base, shared, 0, self.rng.randint(5, 9))
        prepare = self.ticket(depot, "prepare", base, shared, 0, self.rng.randint(5, 9))
        grade = 2 if counter % 5 == 0 else 1
        release = self.ticket(depot, "cold", base, shared, 0, 7, grade=grade)
        self.link(inspect, release)
        self.link(prepare, release, extra=True)
        if counter % 5 == 1:
            # The preceding consignment's inspection also releases this consignment.
            self.link(inspect - 7, release, extra=True)
        terminal = []
        for point in locations:
            demand = self.rng.randint(45, 125), self.rng.randint(150, 480)
            order = self.ticket(point, "cold", base, shared, 1, self.rng.randint(6, 11), demand, grade)
            self.link(release, order, same=True)
            terminal.append(order)
        self.slot(self.owner("inspect", base), 0, inspect)
        self.slot(self.owner("prepare", base), 0, prepare)
        self.slot(self.owner("cold", base, grade), 0, release, *terminal)

    def maintenance(self, counter, base, shared, locations):
        [point] = locations
        grade = 2 if counter % 5 == 0 else 1
        inspect = self.ticket(point, "inspect", base, shared, 0, self.rng.randint(7, 13))
        part = self.ticket(point, "parts", base, shared, 1, self.rng.randint(6, 10), (25, 90))
        repair = self.ticket(point, "repair", base, shared, 0, self.rng.randint(35, 53), grade=grade)
        accept = self.ticket(point, "inspect", base, shared, 0, self.rng.randint(7, 12))
        self.link(inspect, repair)
        self.link(part, repair, extra=True)
        self.link(repair, accept)
        self.slot(self.owner("inspect", base), 0, inspect)
        self.slot(self.owner("parts", base), 0, part)
        self.slot(self.owner("repair", base, grade), 0, repair)
        self.slot(self.owner("inspect", base), 1, accept)

    def appliance(self, counter, base, shared, locations):
        [point] = locations
        grade = 2 if counter % 7 == 0 else 1
        deliver = self.ticket(point, "appliance", base, shared, 1, self.rng.randint(10, 16),
                              (self.rng.randint(40, 105), self.rng.randint(180, 850)))
        install = self.ticket(point, "appliance", base, shared, 0, self.rng.randint(28, 44), grade=grade)
        pickup = self.ticket(point, "appliance", base, shared, 2, self.rng.randint(7, 12),
                             (self.rng.randint(35, 110), self.rng.randint(160, 880)))
        can_split = counter % 9 == 3
        self.link(deliver, install, same=not can_split)
        self.link(install, pickup, same=True)
        owner = self.owner("appliance", base, grade)
        other = self.owner("appliance", base, excluded=owner) if can_split else None
        if other is None:
            self.slot(owner, 1, deliver, install, pickup)
        else:
            self.slot(other, 0, deliver)
            self.slot(owner, 2, install, pickup)

    def ordered_routes(self):
        def time(location, ticket):
            return self.roads.seconds(location, self.tickets[ticket]["location"])

        def visit_seconds(sequence, agent):
            locations = [agent["startLocation"], *[self.tickets[t]["location"] for t in sequence],
                         agent["endLocation"]]
            return sum(self.roads.seconds(a, b) for a, b in zip(locations, locations[1:]))

        original, improved = [], []
        for index, agent in enumerate(self.agents):
            bundles = self.bundles[index]
            if not bundles:
                continue
            raw = [ticket for _, stops in sorted(bundles, key=lambda row: row[0]) for ticket in stops]
            candidate = []
            last = agent["startLocation"]
            for phase in sorted({phase for phase, _ in bundles}):
                todo = [stops for key, stops in bundles if key == phase]
                while todo:
                    stops = todo.pop(min(range(len(todo)), key=lambda i: time(last, todo[i][0])))
                    candidate.append(stops[0])
                    last = self.tickets[stops[0]]["location"]
                    tail = stops[1:]
                    # Cold terminal stops all follow the first visit and are mutually independent.
                    if len(stops) == 5:
                        while tail:
                            nearest = min(tail, key=lambda t: time(last, t))
                            tail.remove(nearest)
                            candidate.append(nearest)
                            last = self.tickets[nearest]["location"]
                    else:
                        candidate.extend(tail)
                        last = self.tickets[stops[-1]]["location"]
            original.append({"agent": index, "tickets": raw})
            result = min((candidate, raw), key=lambda route: visit_seconds(route, agent))
            improved.append({"agent": index, "tickets": result})
        return {"routes": original}, {"routes": improved}


def plan(identifier, roads, industry, seed, smoke=False):
    units, roles = PROFILES[industry][int(smoke)]
    rng = random.Random(seed)
    counts = {group: units // len(roads.groups) + (index < units % len(roads.groups))
              for index, group in enumerate(roads.groups)}
    builder = Builder(identifier, roads, counts, roles, seed)
    groups = [group for group in roads.groups for _ in range(counts[group])]
    rng.shuffle(groups)
    candidates = {group for group, _, _ in builder.alternatives}
    flexible = [index for index, group in enumerate(groups) if group in candidates]
    shared_units = set(rng.sample(flexible, min(len(flexible), round(units * 0.20))))
    points = {group: list(locations[1:]) for group, locations in roads.by_group.items()}
    for samples in points.values():
        rng.shuffle(samples)
    destinations = 4 if industry == "cold" else 1
    for counter, group in enumerate(groups):
        if len(points[group]) < destinations:
            raise ValueError(f"{group} has too few connected road samples")
        locations = [points[group].pop() for _ in range(destinations)]
        shared = group if counter in shared_units else None
        getattr(builder, industry)(counter, builder.primary[group], shared, locations)
    original, improved = builder.ordered_routes()
    table = roads.freeze(builder.problem, builder.agents, builder.tickets)
    assert len(builder.tickets) <= 1000 and len(builder.agents) <= 200
    return {
        "request": {"problem": builder.problem, "options": {"threads": 1}},
        "original": original, "improved": improved, "table": table,
        "combined_edges": builder.extra_edges,
        "shared_tickets": builder.shared,
    }


def case_seed(config, city, industry):
    return int(digest([config["generation_seed"], city, industry])[:16], 16)
