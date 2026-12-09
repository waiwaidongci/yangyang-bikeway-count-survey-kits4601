"""Late calibration records and the re-check order (复点单) pipeline.

Sequence after a retention plan is chosen:

1. Late calibration records arrive and extend (never shrink) a box's effective
   calibration-valid-until, so some originally flagged gaps are healed.
2. The still-misaligned segments are recomputed from the measured frame.
3. A re-check order is created only for a still-misaligned segment that is
   covered by a reel the retention plan actually kept.
4. Still-misaligned pieces with no retained reel are reported as dropped gaps
   (they stay visible in the generation report) but are never dispatched.

The query path is materialized in ``recheck_orders`` with a covering index and
served through a process-wide snapshot cache for the concurrent read SLA.
"""
from collections import defaultdict
import json
import threading
import time

from ..codec import encode
from ..errors import ServiceError
from . import calibration_gaps, inventory as inputs, observations


_CACHE_LOCK = threading.Lock()
# db file path -> {cache_key: (generation_id, report)}
_CACHE = {}


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS calibration_records (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            record_id TEXT NOT NULL UNIQUE,
            box TEXT NOT NULL,
            valid_until INTEGER NOT NULL,
            source TEXT NOT NULL DEFAULT '',
            received_at INTEGER NOT NULL,
            payload TEXT NOT NULL
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS calibration_records_box ON calibration_records(box, seq)")
    db.execute("""
        CREATE TABLE IF NOT EXISTS recheck_generations (
            generation_id INTEGER PRIMARY KEY AUTOINCREMENT,
            plan_id TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            report TEXT NOT NULL
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS recheck_generations_plan ON recheck_generations(plan_id, generation_id)")
    db.execute("""
        CREATE TABLE IF NOT EXISTS recheck_orders (
            order_id TEXT NOT NULL,
            generation_id INTEGER NOT NULL REFERENCES recheck_generations(generation_id),
            plan_id TEXT NOT NULL,
            station TEXT NOT NULL,
            start_at INTEGER NOT NULL,
            end_at INTEGER NOT NULL,
            seconds INTEGER NOT NULL,
            reels TEXT NOT NULL,
            parent_start_at INTEGER NOT NULL,
            parent_end_at INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'open',
            created_at INTEGER NOT NULL,
            PRIMARY KEY (generation_id, order_id)
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS recheck_orders_query ON recheck_orders(generation_id, station, start_at)")
    db.execute("CREATE INDEX IF NOT EXISTS recheck_orders_plan_status ON recheck_orders(plan_id, status)")


# ---------------------------------------------------------------------------
# Late calibration records
# ---------------------------------------------------------------------------

def submit_calibration(db, data):
    inputs.fields(data, ("records",))
    raw_records = data["records"]
    if not isinstance(raw_records, list) or not 1 <= len(raw_records) <= 50:
        raise ValueError("records requires an array of 1–50 calibration records")
    normalized = []
    seen = set()
    for value in raw_records:
        inputs.fields(value, ("record_id", "box", "valid_until"), ("source", "received_at"))
        record_id = inputs.token(value["record_id"], "record_id")
        box = inputs.token(value["box"], "box")
        valid_until = inputs.timestamp(value["valid_until"], "valid_until")
        source = inputs.text(value["source"], "source", 120) if "source" in value else ""
        received_at = (inputs.timestamp(value["received_at"], "received_at")
                       if "received_at" in value else int(time.time()))
        if record_id in seen:
            raise ValueError(f"Duplicate calibration record: {record_id}")
        seen.add(record_id)
        normalized.append({"record_id": record_id, "box": box, "valid_until": valid_until,
                           "source": source, "received_at": received_at})
    accepted, replayed = [], []
    for record in normalized:
        payload = encode(record)
        previous = db.execute("SELECT payload FROM calibration_records WHERE record_id=?",
                              (record["record_id"],)).fetchone()
        if previous:
            if previous["payload"] != payload:
                raise ServiceError(409, "calibration_record_conflict",
                                    f"record_id {record['record_id']} already names different calibration data")
            replayed.append(record["record_id"])
            continue
        db.execute("""INSERT INTO calibration_records(record_id, box, valid_until, source, received_at, payload)
                     VALUES (?, ?, ?, ?, ?, ?)""",
                   (record["record_id"], record["box"], record["valid_until"], record["source"],
                    record["received_at"], payload))
        accepted.append(record["record_id"])
    return {"accepted": len(accepted), "accepted_records": accepted,
            "replayed_records": replayed,
            "record_count": db.execute("SELECT COUNT(*) FROM calibration_records").fetchone()[0]}


def late_records(db):
    return [json.loads(row["payload"])
            for row in db.execute("SELECT payload FROM calibration_records ORDER BY seq").fetchall()]


# ---------------------------------------------------------------------------
# Order generation
# ---------------------------------------------------------------------------

def _load_plan(db, plan_id):
    row = db.execute("SELECT * FROM reel_plans WHERE plan_id=?", (plan_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "plan_unknown", "Create a video reel retention plan before generating recheck orders")
    return row, json.loads(row["input"]), json.loads(row["result"])


def _retained_coverage(plan_input, result):
    """Merge coverage intervals of the reels kept by the recommended plan."""
    coverage = defaultdict(list)
    reels_by_id = {reel["reel_id"]: reel for reel in plan_input["reels"]}
    for reel_id in result["selected_reel_ids"]:
        for cover in reels_by_id[reel_id]["covers"]:
            coverage[cover["site"]].append((cover["start_at"], cover["end_at"]))
    merged = {site: calibration_gaps.merge_intervals(intervals) for site, intervals in coverage.items()}
    return reels_by_id, merged


def _reels_covering(piece, site, reels_by_id, result):
    start, end = piece
    ids = []
    for reel_id in result["selected_reel_ids"]:
        for cover in reels_by_id[reel_id]["covers"]:
            if cover["site"] == site and cover["start_at"] <= start and end <= cover["end_at"]:
                ids.append(reel_id)
                break
    return sorted(set(ids))


def _current_gaps_from_explicit(plan_input, records):
    """Recompute standalone-plan gaps, honoring optional box expiry corrections."""
    late_expiry = defaultdict(int)
    for record in records:
        late_expiry[record["box"]] = max(late_expiry[record["box"]], record["valid_until"])
    per_site = defaultdict(list)
    for gap in plan_input["gaps"]:
        start, end = gap["start_at"], gap["end_at"]
        if "box" in gap and "expires_at" in gap:
            expiry = max(gap["expires_at"], late_expiry.get(gap["box"], gap["expires_at"]))
            start = max(start, expiry)
        if end > start:
            per_site[gap["site"]].append((start, end))
    current = {}
    for site, intervals in per_site.items():
        merged = calibration_gaps.merge_intervals(intervals)
        current[site] = {
            "seconds": sum(end - start for start, end in merged),
            "idle_wait_seconds": 0,
            "segments": [{"start_at": start, "end_at": end, "seconds": end - start, "idle_seconds": 0}
                         for start, end in merged],
        }
    return current


def _intersect(parent, cuts):
    pieces = []
    for cut_start, cut_end in cuts:
        left, right = max(parent[0], cut_start), min(parent[1], cut_end)
        if right > left:
            pieces.append((left, right))
    return calibration_gaps.merge_intervals(pieces)


def generate_orders(db, data, now=None):
    inputs.fields(data, ("plan_id",))
    plan_id = inputs.token(data["plan_id"], "plan_id")
    row, plan_input, result = _load_plan(db, plan_id)
    created_at = int(time.time()) if now is None else inputs.timestamp(now, "now")

    records = late_records(db)
    stream = revision = None
    calibration_state = {}
    if plan_input.get("stream"):
        frame = observations.load(db, plan_input["stream"], row["revision"])
        if frame is None:
            raise ServiceError(404, "frame_unknown", "The plan's measurement revision is no longer available")
        catalog = observations.known_inventory(db, frame)
        expiry = calibration_gaps.effective_expiry(catalog, records)
        current = calibration_gaps.station_misalignment(frame.rows, expiry)
        stream, revision = frame.stream, frame.revision
        base_expiry = {box_id: box["tested_until"] for box_id, box in catalog.items()}
        calibration_state = {box: {"catalog_valid_until": base_expiry.get(box),
                                   "effective_valid_until": expiry.get(box)}
                             for box in sorted(expiry)}
    else:
        current = _current_gaps_from_explicit(plan_input, records)

    reels_by_id, retained_merged = _retained_coverage(plan_input, result)

    orders, dropped = [], []
    for site in sorted(current):
        for segment in current[site]["segments"]:
            parent = (segment["start_at"], segment["end_at"])
            cuts = retained_merged.get(site, [])
            for piece in _intersect(parent, cuts):
                orders.append({
                    "order_id": f"RC-{plan_id}-{site}-{piece[0]}-{piece[1]}",
                    "plan_id": plan_id, "station": site,
                    "start_at": piece[0], "end_at": piece[1], "seconds": piece[1] - piece[0],
                    "reel_ids": _reels_covering(piece, site, reels_by_id, result),
                    "parent_start_at": parent[0], "parent_end_at": parent[1],
                    "reason": "still_misaligned_and_retained_footage",
                    "status": "open",
                })
            for piece in calibration_gaps.subtract_intervals(parent, cuts):
                dropped.append({
                    "gap_id": f"DG-{plan_id}-{site}-{piece[0]}-{piece[1]}",
                    "plan_id": plan_id, "station": site,
                    "start_at": piece[0], "end_at": piece[1], "seconds": piece[1] - piece[0],
                    "reason": "still_misaligned_without_retained_reel",
                })

    original_seconds = result["total_gap_seconds"]
    current_seconds = sum(info["seconds"] for info in current.values())
    report = {
        "plan_id": plan_id,
        "stream": stream,
        "revision": revision,
        "generated_at": created_at,
        "late_record_ids": [record["record_id"] for record in records],
        "calibration": calibration_state,
        "retained_reel_ids": result["selected_reel_ids"],
        "original_gap_seconds": original_seconds,
        "still_misaligned_seconds": current_seconds,
        "healed_seconds": max(0, original_seconds - current_seconds),
        "order_count": len(orders),
        "order_seconds": sum(order["seconds"] for order in orders),
        "orders": sorted(orders, key=lambda order: (order["station"], order["start_at"], order["order_id"])),
        "dropped_gap_count": len(dropped),
        "dropped_gap_seconds": sum(gap["seconds"] for gap in dropped),
        "dropped_gaps": sorted(dropped, key=lambda gap: (gap["station"], gap["start_at"], gap["gap_id"])),
    }

    cursor = db.execute("INSERT INTO recheck_generations(plan_id, created_at, report) VALUES (?, ?, ?)",
                        (plan_id, created_at, encode(report)))
    generation_id = cursor.lastrowid
    db.executemany("""INSERT INTO recheck_orders(order_id, generation_id, plan_id, station, start_at, end_at,
                                                seconds, reels, parent_start_at, parent_end_at, status, created_at)
                     VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?)""",
                   [(order["order_id"], generation_id, plan_id, order["station"], order["start_at"],
                     order["end_at"], order["seconds"], encode(order["reel_ids"]),
                     order["parent_start_at"], order["parent_end_at"], created_at)
                    for order in report["orders"]])
    report["generation_id"] = generation_id
    _invalidate_cache(_db_path(db))
    return report


def _latest_generation_id(db, plan_id=None):
    if plan_id is not None:
        row = db.execute("SELECT MAX(generation_id) FROM recheck_generations WHERE plan_id=?",
                          (plan_id,)).fetchone()
    else:
        row = db.execute("SELECT MAX(generation_id) FROM recheck_generations").fetchone()
    return row[0] if row and row[0] is not None else None


def _order_row(row):
    return {"order_id": row["order_id"], "generation_id": row["generation_id"], "plan_id": row["plan_id"],
            "station": row["station"], "start_at": row["start_at"], "end_at": row["end_at"],
            "seconds": row["seconds"], "reel_ids": json.loads(row["reels"]),
            "parent_start_at": row["parent_start_at"], "parent_end_at": row["parent_end_at"],
            "status": row["status"]}


def list_orders(db, data):
    inputs.fields(data, (), ("plan_id", "station", "status", "limit", "generation_id"))
    limit = inputs.number(data.get("limit", 100), "limit", 1, 500)
    station = inputs.token(data["station"], "station") if "station" in data else None
    status = inputs.token(data["status"], "status") if "status" in data else None
    generation_id = data.get("generation_id")
    if generation_id is not None:
        generation_id = inputs.number(generation_id, "generation_id", 1, 2**62)
    plan_id = inputs.token(data["plan_id"], "plan_id") if "plan_id" in data else None
    if generation_id is None:
        generation_id = _latest_generation_id(db, plan_id)
    if generation_id is None:
        return {"generation_id": None, "plan_id": plan_id, "orders": [], "count": 0, "limit": limit}
    clauses = ["generation_id=?"]
    params = [generation_id]
    if station:
        clauses.append("station=?")
        params.append(station)
    if status:
        clauses.append("status=?")
        params.append(status)
    params.append(limit)
    rows = db.execute(f"""SELECT * FROM recheck_orders WHERE {' AND '.join(clauses)}
                          ORDER BY station, start_at, order_id LIMIT ?""", params)
    orders = [_order_row(row) for row in rows]
    return {"generation_id": generation_id, "plan_id": plan_id, "orders": orders,
            "count": len(orders), "limit": limit}


def generation_report(db, data):
    inputs.fields(data, (), ("plan_id", "generation_id"))
    generation_id = data.get("generation_id")
    if generation_id is not None:
        generation_id = inputs.number(generation_id, "generation_id", 1, 2**62)
        row = db.execute("SELECT report FROM recheck_generations WHERE generation_id=?",
                         (generation_id,)).fetchone()
    else:
        plan_id = inputs.token(data["plan_id"], "plan_id") if "plan_id" in data else None
        generation_id = _latest_generation_id(db, plan_id)
        if generation_id is None:
            raise ServiceError(404, "recheck_generation_unknown", "Generate a recheck order set first")
        row = db.execute("SELECT report FROM recheck_generations WHERE generation_id=?",
                         (generation_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "recheck_generation_unknown", "No such recheck generation")
    report = json.loads(row["report"])
    report["generation_id"] = generation_id
    return report


# ---------------------------------------------------------------------------
# Fast concurrent read path with snapshot cache (p95 SLA)
# ---------------------------------------------------------------------------

def _db_path(db):
    row = db.execute("PRAGMA database_list").fetchone()
    return row[2] if row else ":memory:"


def _invalidate_cache(path):
    with _CACHE_LOCK:
        _CACHE.pop(path, None)


def fast_query(app, params):
    """Serve GET /v1/recheck-orders from a materialized snapshot cache."""
    plan_id = params.get("plan_id")
    station = params.get("station")
    limit = params.get("limit", 100)
    if plan_id is not None:
        plan_id = inputs.token(plan_id, "plan_id")
    if station is not None:
        station = inputs.token(station, "station")
    if type(limit) is not int or not 1 <= limit <= 500:
        raise ServiceError(400, "invalid_limit", "Use an integer limit between 1 and 500")

    with app.storage.connection() as db:
        path = _db_path(db)
        generation_id = _latest_generation_id(db, plan_id)
        if generation_id is None:
            return {"generation_id": None, "plan_id": plan_id, "orders": [], "count": 0}
        cache_key = plan_id or "*"
        with _CACHE_LOCK:
            bucket = _CACHE.get(path)
            cached = bucket.get(cache_key) if bucket else None
        if cached is not None and cached[0] == generation_id:
            report = cached[1]
        else:
            row = db.execute("SELECT report FROM recheck_generations WHERE generation_id=?",
                             (generation_id,)).fetchone()
            report = json.loads(row["report"])
            with _CACHE_LOCK:
                _CACHE.setdefault(path, {})[cache_key] = (generation_id, report)
        orders = report["orders"]
        if station:
            orders = [order for order in orders if order["station"] == station]
        page = orders[:limit]
        return {"generation_id": generation_id, "plan_id": report.get("plan_id", plan_id),
                "orders": [{"order_id": order["order_id"], "station": order["station"],
                            "start_at": order["start_at"], "end_at": order["end_at"],
                            "seconds": order["seconds"], "reel_ids": order["reel_ids"],
                            "status": order.get("status", "open")} for order in page],
                "count": len(page), "total": len(orders)}
