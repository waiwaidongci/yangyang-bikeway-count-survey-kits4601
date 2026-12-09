"""Whole-reel retention planning under a storage budget.

Physical video reels are stored as whole files (a reel is either kept or
dropped, never split).  Several reels may film the same station and the same
segment, so recovered seconds are the *union* of covered gap atoms -- overlap
is never double counted.  Each station has its own recoverable-seconds cap
(``gap_cap_seconds``); the credited contribution of a station is
``min(cap, unique covered gap seconds)``.

The planner reports an optimum for every requested storage tier ("逐档报数"),
plus the recommendation for the real capacity and a structured cost account
of kept/dropped reels and lost gap pieces.

The optimizer is an exact branch-and-bound search over reel subsets.  The
objective is monotone submodular (weighted interval coverage followed by a
per-station cap), so summing each remaining reel's marginal against the
current union is a valid upper bound for pruning.
"""
from collections import defaultdict
import json
import uuid

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import calibration_gaps, inventory as inputs, observations


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS reel_plans (
            plan_id TEXT PRIMARY KEY,
            stream TEXT,
            revision INTEGER,
            capacity_mb INTEGER NOT NULL,
            digest TEXT NOT NULL,
            input TEXT NOT NULL,
            result TEXT NOT NULL,
            created_at INTEGER NOT NULL
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS reel_plans_created ON reel_plans(created_at DESC)")


# ---------------------------------------------------------------------------
# Input normalization
# ---------------------------------------------------------------------------

def _station_spec(value, known_sites):
    inputs.fields(value, ("site",), ("label", "gap_cap_seconds"))
    site = inputs.token(value["site"], "station.site")
    known_sites.add(site)
    label = inputs.text(value["label"], "station.label", 80) if "label" in value else None
    cap = None
    if "gap_cap_seconds" in value:
        cap = inputs.number(value["gap_cap_seconds"], "gap_cap_seconds", 1, 10**9)
    return site, {"site": site, "label": label, "gap_cap_seconds": cap}


def _cover(value):
    inputs.fields(value, ("site", "start_at", "end_at"), ("segment_id",))
    site = inputs.token(value["site"], "cover.site")
    start, end = inputs.interval(value)
    segment_id = inputs.token(value["segment_id"], "segment_id") if "segment_id" in value else None
    return {"site": site, "start_at": start, "end_at": end, "segment_id": segment_id}


def _reel(value, sites):
    inputs.fields(value, ("reel_id", "size_mb", "covers"), ("label",))
    reel_id = inputs.token(value["reel_id"], "reel_id")
    size = inputs.number(value["size_mb"], "size_mb", 1, 100000)
    label = inputs.text(value["label"], "reel.label", 80) if "label" in value else None
    raw_covers = value["covers"]
    if not isinstance(raw_covers, list) or not 1 <= len(raw_covers) <= 24:
        raise ValueError("A reel requires 1–24 coverage intervals")
    covers = [_cover(cover) for cover in raw_covers]
    for cover in covers:
        sites.add(cover["site"])
    return {"reel_id": reel_id, "size_mb": size, "label": label, "covers": covers}


def resolve_demand(db, data):
    """Return ``(gaps, stream, revision)`` from explicit gaps or a frame."""
    if "gaps" in data and "stream" in data:
        raise ValueError("Supply either stream or gaps for the misalignment demand, not both")
    if "gaps" in data:
        raw_gaps = data["gaps"]
        if not isinstance(raw_gaps, list) or not 1 <= len(raw_gaps) <= 300:
            raise ValueError("gaps requires an array of 1–300 intervals")
        gaps = []
        for value in raw_gaps:
            inputs.fields(value, ("site", "start_at", "end_at"), ("gap_id", "box", "expires_at"))
            site = inputs.token(value["site"], "gap.site")
            start, end = inputs.interval(value)
            gap = {"site": site, "start_at": start, "end_at": end}
            if "gap_id" in value:
                gap["gap_id"] = inputs.token(value["gap_id"], "gap_id")
            if "box" in value:
                gap["box"] = inputs.token(value["box"], "gap.box")
            if "expires_at" in value:
                gap["expires_at"] = inputs.timestamp(value["expires_at"], "gap.expires_at")
            gaps.append(gap)
        return gaps, None, None
    if "stream" in data:
        stream = inputs.token(data["stream"], "stream")
        revision = inputs.number(data["revision"], "revision", 1, 2**62) if "revision" in data else None
        frame = observations.load(db, stream, revision)
        if frame is None:
            raise ServiceError(404, "frame_unknown", "Record a measurement frame before planning reel retention")
        catalog = observations.known_inventory(db, frame)
        expiry = {box_id: box["tested_until"] for box_id, box in catalog.items()}
        rollup = calibration_gaps.station_misalignment(frame.rows, expiry)
        gaps = []
        for site, info in sorted(rollup.items()):
            for index, segment in enumerate(info["segments"]):
                gaps.append({"site": site, "start_at": segment["start_at"], "end_at": segment["end_at"],
                              "gap_id": f"{site}:{index}"})
        if not gaps:
            raise ServiceError(409, "no_misalignment", "The frame has no calibration gaps to recover with video")
        return gaps, stream, frame.revision
    raise ValueError("Provide stream (measured frame) or gaps (explicit intervals) to plan retention")


def normalize(data, db):
    inputs.fields(data, ("capacity_mb", "reels"),
                  ("plan_id", "stream", "revision", "tiers_mb", "stations", "gaps", "note"))
    capacity = inputs.number(data["capacity_mb"], "capacity_mb", 1, 100000)
    raw_reels = data["reels"]
    if not isinstance(raw_reels, list) or not 1 <= len(raw_reels) <= 40:
        raise ValueError("reels requires an array of 1–40 whole reels")

    sites = set()
    station_specs = {}
    for raw_station in data.get("stations", []):
        if not isinstance(raw_station, dict):
            raise ValueError("stations must be objects")
        site, spec = _station_spec(raw_station, sites)
        if site in station_specs:
            raise ValueError(f"Station names must be distinct: {site}")
        station_specs[site] = spec

    reels = [_reel(raw_reel, sites) for raw_reel in raw_reels]
    reel_ids = [reel["reel_id"] for reel in reels]
    if len(set(reel_ids)) != len(reel_ids):
        raise ValueError("Reel identifiers must be distinct")

    tiers = None
    if "tiers_mb" in data:
        raw_tiers = data["tiers_mb"]
        if not isinstance(raw_tiers, list) or not 1 <= len(raw_tiers) <= 12:
            raise ValueError("tiers_mb requires 1–12 integer budgets")
        tiers = sorted({inputs.number(budget, "tiers_mb", 1, 100000) for budget in raw_tiers})

    gaps, stream, revision = resolve_demand(db, data)
    for gap in gaps:
        sites.add(gap["site"])

    gap_totals = defaultdict(int)
    for gap in gaps:
        gap_totals[gap["site"]] += gap["end_at"] - gap["start_at"]

    caps, labels = {}, {}
    for site in sorted(sites):
        spec = station_specs.get(site)
        labels[site] = spec["label"] if spec else None
        caps[site] = spec["gap_cap_seconds"] if spec and spec["gap_cap_seconds"] is not None else gap_totals.get(site, 0)

    atoms = build_atoms(gaps, reels)
    if not atoms:
        raise ServiceError(409, "no_coverage_atoms", "Reel coverage does not intersect any reported gap")
    return {"capacity": capacity, "tiers": tiers, "reels": reels, "gaps": gaps,
            "stream": stream, "revision": revision, "sites": sorted(sites),
            "caps": dict(caps), "labels": dict(labels), "gap_totals": dict(gap_totals), "atoms": atoms}


# ---------------------------------------------------------------------------
# Geometry and exact optimization
# ---------------------------------------------------------------------------

def build_atoms(gaps, reels):
    """Coordinate-compress demand gaps and coverage boundaries per station.

    Returns the list of demand atoms (elementary intervals lying inside a gap)
    and attaches a coverage bitmask to every reel.
    """
    atoms = []
    for site in sorted({gap["site"] for gap in gaps}):
        site_gaps = [gap for gap in gaps if gap["site"] == site]
        endpoints = set()
        for gap in site_gaps:
            endpoints.add(gap["start_at"])
            endpoints.add(gap["end_at"])
        for reel in reels:
            for cover in reel["covers"]:
                if cover["site"] == site:
                    endpoints.add(cover["start_at"])
                    endpoints.add(cover["end_at"])
        points = sorted(endpoints)
        for left, right in zip(points, points[1:]):
            if right <= left:
                continue
            if any(gap["start_at"] <= left and right <= gap["end_at"] for gap in site_gaps):
                atoms.append({"site": site, "start_at": left, "end_at": right, "seconds": right - left})
    for reel in reels:
        mask = 0
        for cover in reel["covers"]:
            for index, atom in enumerate(atoms):
                if (atom["site"] == cover["site"]
                        and cover["start_at"] <= atom["start_at"]
                        and atom["end_at"] <= cover["end_at"]):
                    mask |= 1 << index
        reel["mask"] = mask
    return atoms


def mask_value(mask, atoms, caps):
    """Credited seconds and per-station covered seconds for a union mask."""
    covered = defaultdict(int)
    bits = mask
    while bits:
        bit = bits & -bits
        index = bit.bit_length() - 1
        atom = atoms[index]
        covered[atom["site"]] += atom["seconds"]
        bits ^= bit
    value = 0
    per_site = {}
    for site, cap in caps.items():
        seconds = covered.get(site, 0)
        credited = min(cap, seconds)
        per_site[site] = {"covered_seconds": seconds, "credited_seconds": credited}
        value += credited
    return value, dict(per_site)


def optimize_budget(reels, atoms, caps, budget):
    """Exact best subset under ``budget`` MB.

    Tie break: maximum credited seconds, then minimum used MB, then the
    lexicographically smallest sorted reel-id tuple (fully deterministic).
    """
    n = len(reels)
    standalone = [mask_value(reel["mask"], atoms, caps)[0] for reel in reels]
    order = sorted(range(n), key=lambda i: (-standalone[i] / reels[i]["size_mb"], reels[i]["reel_id"]))

    best = {"value": -1, "cost": 0, "mask": 0, "ids": ()}

    def candidate_key(value, cost, ids):
        return (-value, cost, tuple(sorted(ids)))

    def dfs(position, cost, mask, chosen):
        value, _ = mask_value(mask, atoms, caps)
        ids = tuple(chosen)
        if candidate_key(value, cost, ids) < candidate_key(best["value"], best["cost"], best["ids"]):
            best.update(value=value, cost=cost, mask=mask, ids=ids)
        if position == n:
            return
        # Valid upper bound: current value plus the sum of each remaining
        # reel's marginal evaluated against the *current* union.  The capped
        # coverage objective is monotone submodular, so any completion gains no
        # more than the sum of these standalone marginals.
        upper = value
        for offset in range(position, n):
            reel = reels[order[offset]]
            upper += mask_value(mask | reel["mask"], atoms, caps)[0] - value
        if upper < best["value"]:
            return
        index = order[position]
        reel = reels[index]
        if cost + reel["size_mb"] <= budget:
            chosen.append(reel["reel_id"])
            dfs(position + 1, cost + reel["size_mb"], mask | reel["mask"], chosen)
            chosen.pop()
        dfs(position + 1, cost, mask, chosen)

    dfs(0, 0, 0, [])
    chosen_set = set(best["ids"])
    best["ids"] = tuple(sorted(best["ids"]))
    best["reel_indexes"] = [i for i, reel in enumerate(reels) if reel["reel_id"] in chosen_set]
    return best


# ---------------------------------------------------------------------------
# Result assembly
# ---------------------------------------------------------------------------

def _uncovered_gaps(gaps, mask, atoms):
    covered_intervals = defaultdict(list)
    bits = mask
    while bits:
        bit = bits & -bits
        atom = atoms[bit.bit_length() - 1]
        covered_intervals[atom["site"]].append((atom["start_at"], atom["end_at"]))
        bits ^= bit
    lost = []
    for gap in gaps:
        pieces = calibration_gaps.subtract_intervals(
            (gap["start_at"], gap["end_at"]), covered_intervals.get(gap["site"], []))
        for start, end in pieces:
            lost.append({"site": gap["site"], "start_at": start, "end_at": end, "seconds": end - start})
    return lost


def _tier_result(budget, choice, instance):
    reels, atoms, caps = instance["reels"], instance["atoms"], instance["caps"]
    _, per_site = mask_value(choice["mask"], atoms, caps)
    by_id = {reel["reel_id"]: reel for reel in reels}
    stations = []
    for site in instance["sites"]:
        gap_seconds = instance["gap_totals"].get(site, 0)
        covered = per_site.get(site, {}).get("covered_seconds", 0)
        credited = per_site.get(site, {}).get("credited_seconds", 0)
        stations.append({
            "site": site,
            "label": instance["labels"].get(site),
            "gap_seconds": gap_seconds,
            "gap_cap_seconds": caps[site],
            "covered_seconds": covered,
            "credited_seconds": credited,
            "uncovered_gap_seconds": max(0, gap_seconds - covered),
        })
    selected = [by_id[rid] for rid in choice["ids"]]
    return {
        "budget_mb": budget,
        "max_recovered_seconds": choice["value"],
        "used_mb": choice["cost"],
        "free_mb": budget - choice["cost"],
        "reel_count": len(selected),
        "selected_reel_ids": list(choice["ids"]),
        "selected_reels": [{"reel_id": reel["reel_id"], "size_mb": reel["size_mb"], "label": reel["label"],
                            "covers": reel["covers"]} for reel in selected],
        "per_station": stations,
        "uncovered_gaps": _uncovered_gaps(instance["gaps"], choice["mask"], atoms),
        "mask": choice["mask"],
    }


def _cost_account(instance, recommended):
    reels, atoms, caps = instance["reels"], instance["atoms"], instance["caps"]
    selected_ids = set(recommended["selected_reel_ids"])
    by_id = {reel["reel_id"]: reel for reel in reels}
    selected_mask = 0
    for reel in reels:
        if reel["reel_id"] in selected_ids:
            selected_mask |= reel["mask"]

    # Telescoping attribution of the plan total along the same density order
    # the search uses; marginals along any ordering sum to the union value.
    def density_key(reel):
        standalone = mask_value(reel["mask"], atoms, caps)[0]
        return (-standalone / reel["size_mb"], reel["reel_id"])

    attribution = {}
    accumulated = 0
    for reel in sorted((r for r in reels if r["reel_id"] in selected_ids), key=density_key):
        before = mask_value(accumulated, atoms, caps)[0]
        after_value = mask_value(accumulated | reel["mask"], atoms, caps)[0]
        attribution[reel["reel_id"]] = after_value - before
        accumulated |= reel["mask"]

    account = []
    for reel in reels:
        standalone = mask_value(reel["mask"], atoms, caps)[0]
        kept = reel["reel_id"] in selected_ids
        if kept:
            contribution = attribution.get(reel["reel_id"], 0)
            redundancy = 0
        else:
            contribution = 0
            redundancy = mask_value(selected_mask | reel["mask"], atoms, caps)[0] - recommended["max_recovered_seconds"]
        account.append({"reel_id": reel["reel_id"], "size_mb": reel["size_mb"], "label": reel["label"],
                        "kept": kept,
                        "standalone_credited_seconds": standalone,
                        "contribution_seconds": contribution,
                        "redundancy_marginal_seconds": redundancy,
                        "covers": reel["covers"]})
    return account


def _notes(instance, recommended, tiers):
    notes = []
    value = recommended["max_recovered_seconds"]
    cap_total = sum(instance["caps"].values())
    gap_total = sum(instance["gap_totals"].values())
    notes.append(
        f"缺口合计 {gap_total} 秒，各站缺口上限合计 {cap_total} 秒；"
        f"库容 {instance['capacity']}MB 下选定 {recommended['reel_count']} 卷、"
        f"整存占用 {recommended['used_mb']}MB，最多可补 {value} 秒，"
        f"剩余库容 {recommended['free_mb']}MB。")
    for entry in _cost_account(instance, recommended):
        if not entry["kept"] and entry["redundancy_marginal_seconds"] == 0:
            notes.append(
                f"不保留 {entry['reel_id']}（{entry['size_mb']}MB）：其覆盖与已留卷同站同段或被单站上限截断，"
                f"对有效补秒的边际贡献为 0。")
        elif not entry["kept"]:
            notes.append(
                f"不保留 {entry['reel_id']}（{entry['size_mb']}MB）：单独可贡献 {entry['standalone_credited_seconds']} 秒，"
                f"但在当前选卷下边际为 {entry['redundancy_marginal_seconds']} 秒，受库容/更优组合取舍。")
    if value >= cap_total:
        notes.append(f"已达到全线单站上限之和 {cap_total} 秒；继续加卷不能增加受上限承认的补秒。")
    else:
        next_tier = next((tier for tier in tiers if tier["budget_mb"] > instance["capacity"]), None)
        if next_tier:
            delta = next_tier["max_recovered_seconds"] - value
            notes.append(f"当前未触达上限合计；若库容提高到 {next_tier['budget_mb']}MB，最多再补 {delta} 秒。")
    if recommended["uncovered_gaps"]:
        lost_seconds = sum(piece["seconds"] for piece in recommended["uncovered_gaps"])
        notes.append(f"选定卷未覆盖的缺口共 {lost_seconds} 秒，按缺口照报，不进入复点派单。")
    return notes


def build_plan_result(plan_id, data, instance):
    budgets = sorted(set([instance["capacity"]] + (instance["tiers"] or [])))
    tier_results = []
    choices = {}
    for budget in budgets:
        choice = optimize_budget(instance["reels"], instance["atoms"], instance["caps"], budget)
        choices[budget] = choice
        tier_results.append(_tier_result(budget, choice, instance))
    recommended_full = next(tier for tier in tier_results if tier["budget_mb"] == instance["capacity"])
    recommended = {key: value for key, value in recommended_full.items() if key != "mask"}
    tier_table = [{"budget_mb": tier["budget_mb"],
                   "max_recovered_seconds": tier["max_recovered_seconds"],
                   "used_mb": tier["used_mb"],
                   "free_mb": tier["free_mb"],
                   "reel_count": tier["reel_count"],
                   "selected_reel_ids": tier["selected_reel_ids"]}
                  for tier in tier_results]
    tier_deltas = []
    for lower, upper in zip(tier_table, tier_table[1:]):
        tier_deltas.append({
            "from_budget_mb": lower["budget_mb"], "to_budget_mb": upper["budget_mb"],
            "recovered_seconds_delta": upper["max_recovered_seconds"] - lower["max_recovered_seconds"],
            "used_mb_delta": upper["used_mb"] - lower["used_mb"],
            "next_selected_reel_ids": upper["selected_reel_ids"],
        })
    cost_account = _cost_account(instance, recommended_full)
    result = {
        "plan_id": plan_id,
        "stream": instance["stream"],
        "revision": instance["revision"],
        "capacity_mb": instance["capacity"],
        "storage_unit": "MB",
        "total_gap_seconds": sum(instance["gap_totals"].values()),
        "cap_total_seconds": sum(instance["caps"].values()),
        "max_recovered_seconds": recommended["max_recovered_seconds"],
        "selected_reel_ids": recommended["selected_reel_ids"],
        "used_mb": recommended["used_mb"],
        "free_mb": recommended["free_mb"],
        "tier_table": tier_table,
        "tier_deltas": tier_deltas,
        "tiers": [{key: value for key, value in tier.items() if key != "mask"} for tier in tier_results],
        "recommended": recommended,
        "cost_account": cost_account,
        "cost_notes": _notes(instance, recommended_full, tier_results),
        "uncovered_gaps": recommended["uncovered_gaps"],
    }
    return result


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------

def plan(db, data):
    instance = normalize(data, db)
    plan_id = inputs.token(data["plan_id"], "plan_id") if "plan_id" in data else f"RP-{uuid.uuid4().hex[:12]}"
    digest = payload_hash(data)
    existing = db.execute("SELECT digest, result FROM reel_plans WHERE plan_id=?", (plan_id,)).fetchone()
    if existing:
        if existing["digest"] != digest:
            raise ServiceError(409, "plan_conflict", "plan_id already names different retention input")
        return json.loads(existing["result"])
    result = build_plan_result(plan_id, data, instance)
    db.execute("""INSERT INTO reel_plans(plan_id, stream, revision, capacity_mb, digest, input, result, created_at)
                 VALUES (?, ?, ?, ?, ?, ?, ?, strftime('%s','now'))""",
               (plan_id, instance["stream"], instance["revision"], instance["capacity"], digest,
                encode(data), encode(result)))
    return result


def get_plan(db, data):
    inputs.fields(data, ("plan_id",))
    plan_id = inputs.token(data["plan_id"], "plan_id")
    row = db.execute("SELECT result FROM reel_plans WHERE plan_id=?", (plan_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "plan_unknown", "No reel retention plan with this identifier")
    return json.loads(row["result"])


def list_plans(db, data):
    inputs.fields(data, (), ("limit",))
    limit = inputs.number(data.get("limit", 20), "limit", 1, 100)
    rows = db.execute("""SELECT plan_id, stream, revision, capacity_mb, result, created_at
                         FROM reel_plans ORDER BY rowid DESC LIMIT ?""", (limit,))
    plans = []
    for row in rows:
        result = json.loads(row["result"])
        plans.append({"plan_id": row["plan_id"], "stream": row["stream"], "revision": row["revision"],
                      "capacity_mb": row["capacity_mb"], "created_at": row["created_at"],
                      "max_recovered_seconds": result["max_recovered_seconds"],
                      "selected_reel_ids": result["selected_reel_ids"], "used_mb": result["used_mb"]})
    return {"plans": plans}
