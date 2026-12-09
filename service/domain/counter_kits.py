"""Assign portable counters to survey stations without overlapping calibration or channels."""
from collections import defaultdict
from heapq import heappop, heappush

from . import diagnostics as diag, inventory as fields
from . import calibration_gaps


REQUIRED = ("stations", "minimum_battery")
OPTIONAL = ("limit",)
ASSET = ("id", "channels", "firmware", "tested_until", "battery", "frames_per_minute", "hub")
MEASURED = ("event", "box", "channel", "activity", "site", "start_at", "end_at", "frames")


def asset(data):
    fields.fields(data, ASSET)
    return {"id": fields.token(data["id"], "id"), "channels": fields.tags(data["channels"], "channels", 8),
            "firmware": fields.token(data["firmware"], "firmware"), "tested_until": fields.timestamp(data["tested_until"], "tested_until"),
            "battery": fields.number(data["battery"], "battery", 0, 100), "hub": fields.token(data["hub"], "hub"),
            "frames_per_minute": fields.number(data["frames_per_minute"], "frames_per_minute", 1, 300)}


def measurement(data):
    fields.fields(data, MEASURED)
    left, right = fields.interval(data)
    activity = data["activity"]
    if activity not in ("count", "calibration"):
        raise ValueError("Activity must be count or calibration")
    result = {name: fields.token(data[name], name) for name in ("event", "box", "channel", "site")}
    result["channel"] = result["channel"].lower()
    return result | {"activity": activity, "start_at": left, "end_at": right,
                     "frames": fields.number(data["frames"], "frames", 0, 500000)}


def clashes(group):
    heap = []
    for row in sorted(group, key=lambda item: (item["start_at"], item["event"])):
        start = row["start_at"]
        while heap and heap[0][0] <= start:
            heappop(heap)
        for end, witness in sorted(heap):
            yield row["event"], witness, min(end, row["end_at"]) - start
        heappush(heap, (row["end_at"], row["event"]))


def analyze(catalog, rows):
    problems, by_box, by_channel = [], defaultdict(list), defaultdict(list)
    for row in rows:
        event = row["event"]
        box = catalog.get(row["box"])
        if box is None:
            problems.append(diag.finding("unknown_box", event, 1, {"box": row["box"]}))
            continue
        if row["channel"] not in box["channels"]:
            problems.append(diag.finding("channel_unsupported", event, 1, {"box": row["box"], "channel": row["channel"]}))
        if row["activity"] == "count" and row["end_at"] > box["tested_until"]:
            problems.append(diag.finding("calibration_expired", event, row["end_at"] - box["tested_until"], {"tested_until": box["tested_until"]}))
        cap = (row["end_at"] - row["start_at"]) * box["frames_per_minute"] // 60
        if row["frames"] > cap:
            problems.append(diag.finding("frame_rate", event, row["frames"] - cap, {"frames": row["frames"], "capacity": cap}))
        by_box[box["id"]].append(row)
        by_channel[(box["hub"], row["channel"])].append(row)
    for rule, groups in (("box_exclusive", by_box), ("channel_exclusive", by_channel)):
        for items in groups.values():
            for a, b, seconds in clashes(items):
                problems.append(diag.finding(rule, "+".join(sorted((a, b))), seconds, {"events": sorted((a, b))}))
    # Station-centric actual misalignment: merge the expired spans of every
    # count row at a site.  The span starts at calibration expiry, so an hour
    # spent waiting after expiry before the run starts is counted as well.
    expiry_by_box = {box_id: box["tested_until"] for box_id, box in catalog.items()}
    for site, info in sorted(calibration_gaps.station_misalignment(rows, expiry_by_box).items()):
        problems.append(diag.finding("station_calibration_gap", site, info["seconds"],
                                      {"site": site, **info}))
    return problems


def query(data):
    raw = data["stations"]
    if not isinstance(raw, list) or not 1 <= len(raw) <= 4:
        raise ValueError("Configure 1–4 count stations")
    checked = {}
    for row in raw:
        fields.fields(row, ("site", "hub", "channel", "firmware", "start_at", "end_at"))
        first, last = fields.interval(row)
        key = fields.token(row["site"], "site")
        if key in checked:
            raise ValueError("Station names must be distinct")
        checked[key] = {name: fields.token(row[name], name) for name in ("hub", "channel", "firmware")}
        checked[key] |= {"site": key, "start_at": first, "end_at": last, "channel": checked[key]["channel"].lower()}
    return {"stations": checked, "minimum_battery": fields.number(data["minimum_battery"], "minimum_battery", 10, 100),
            "limit": fields.number(data.get("limit", 4), "limit", 1, 8)}


def overlap(a, b):
    return a["start_at"] < b["end_at"] and b["start_at"] < a["end_at"]


def choices(catalog, rows, request, at):
    demands = request["stations"]
    taken = [{"box": row["box"], "hub": catalog[row["box"]]["hub"], "channel": row["channel"],
              "start_at": row["start_at"], "end_at": row["end_at"]} for row in rows if row["box"] in catalog]
    eligible = {}
    for name, station in demands.items():
        eligible[name] = []
        if station["start_at"] < at:
            continue
        for box in catalog.values():
            if box["battery"] < request["minimum_battery"] or station["end_at"] > box["tested_until"]:
                continue
            if box["hub"] != station["hub"] or station["channel"] not in box["channels"] or box["firmware"] != station["firmware"]:
                continue
            if any(overlap(station, row) and (row["box"] == box["id"] or (row["hub"], row["channel"]) == (box["hub"], station["channel"])) for row in taken):
                continue
            eligible[name].append(box)
        eligible[name].sort(key=lambda box: (-box["battery"], box["id"]))
    return eligible


def rank(catalog, rows, request, at):
    eligible = choices(catalog, rows, request, at)
    if any(not available for available in eligible.values()):
        return []
    names = sorted(eligible, key=lambda name: (len(eligible[name]), name))
    ordered = [request["stations"][name] for name in names]
    suffix = [sum(eligible[key][0]["battery"] for key in names[index:]) for index in range(len(names) + 1)]
    best = []

    def bind(selected, score):
        index = len(selected)
        if len(best) == request["limit"] and score + suffix[index] < best[-1]["score"]:
            return
        if index == len(names):
            chosen = {station["site"]: box for station, box in zip(ordered, selected, strict=True)}
            identity = "+".join(chosen[key]["id"] for key in sorted(chosen))
            antennae = {name: box["id"] for name, box in sorted(chosen.items())}
            best.append({"id": identity, "score": score, "stations": antennae,
                         "release_until": min(site["start_at"] for site in ordered)})
            best.sort(key=lambda option: (-option["score"], option["id"]))
            del best[request["limit"]:]
            return
        station = ordered[index]
        for box in eligible[station["site"]]:
            if any(overlap(station, prior) and (old["id"] == box["id"] or (prior["hub"], prior["channel"]) == (station["hub"], station["channel"]))
                   for prior, old in zip(ordered, selected)):
                continue
            bind([*selected, box], score + box["battery"])
    bind([], 0)
    return best


def calibration_overview(db, data):
    fields.fields(data, ("stream", "hub"))
    from . import observations
    frame = observations.current_version(db, fields.token(data["stream"], "stream"))
    inventory = observations.known_inventory(db, frame)
    hub = fields.token(data["hub"], "hub")
    at_hub = {box["id"] for box in inventory.values() if box["hub"] == hub}
    windows = {key: [] for key in sorted(at_hub)}
    for entry in frame.rows:
        if entry["box"] in at_hub and entry["activity"] == "calibration":
            windows[entry["box"]].append([entry["start_at"], entry["end_at"]])
    return frame.describe() | {"hub": hub, "calibration": windows}


ACTIONS = {"inspect-counter-calibration-windows": calibration_overview}
