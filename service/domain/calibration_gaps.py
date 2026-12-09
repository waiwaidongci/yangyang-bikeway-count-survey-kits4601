"""Actual out-of-calibration time per station.

Timing conventions (see DOMAIN.md): all times are Unix UTC seconds and every
interval is half-open ``[start_at, end_at)``.

A counter box whose calibration is valid through ``tested_until`` is treated as
mis-calibrated for ``t >= tested_until``.  When a count run only starts after
the expiry instant (``start_at > tested_until``), the span from expiry to the
run start is the operator's idle wait ("空等一小时") and is part of the
station's real misalignment time.  The per-event residual used by the incident
stream is therefore the whole ``[tested_until, end_at)`` span; this module
merges those spans per station so overlapping events/boxes are never counted
twice and the wait prefix stays visible as its own seconds.
"""
from collections import defaultdict


def merge_intervals(intervals):
    """Merge half-open intervals; return sorted disjoint ``(start, end)`` pairs."""
    ordered = sorted((int(start), int(end)) for start, end in intervals if int(end) > int(start))
    merged = []
    for start, end in ordered:
        if not merged or start > merged[-1][1]:
            merged.append([start, end])
        elif end > merged[-1][1]:
            merged[-1][1] = end
    return [(start, end) for start, end in merged]


def interval_seconds(intervals):
    """Union length of a collection of half-open intervals."""
    return sum(end - start for start, end in merge_intervals(intervals))


def intersect_length(interval, cuts):
    """Total length of ``interval`` covered by the merged ``cuts`` intervals."""
    left, right = interval
    total = 0
    for cut_start, cut_end in cuts:
        total += max(0, min(right, cut_end) - max(left, cut_start))
    return total


def subtract_intervals(base, cuts):
    """Remove ``cuts`` (any intervals) from ``base``; return disjoint pieces."""
    remaining = [base]
    for cut_start, cut_end in merge_intervals(cuts):
        updated = []
        for start, end in remaining:
            if cut_end <= start or cut_start >= end:
                updated.append((start, end))
                continue
            if cut_start > start:
                updated.append((start, min(cut_start, end)))
            if cut_end < end:
                updated.append((max(cut_end, start), end))
        remaining = [(start, end) for start, end in updated if end > start]
    return sorted(remaining)


def row_misalignment(row, valid_until):
    """Return ``(gap_interval, wait_interval)`` for one count row.

    ``gap_interval`` is the full mis-calibrated span ``[valid_until, row.end_at)``
    (empty when the run ended no later than the validity end).  ``wait_interval``
    is the expired-before-start idle prefix ``[valid_until, row.start_at)``.
    """
    expiry = int(valid_until)
    start = int(row["start_at"])
    end = int(row["end_at"])
    if end <= expiry:
        return None, None
    gap = (expiry, end)
    wait = (expiry, start) if start > expiry else None
    return gap, wait


def station_misalignment(rows, expiry_by_box):
    """Merge every count row's mis-calibrated spans by station.

    ``expiry_by_box`` maps a box id to its effective calibration-valid-until
    (catalog ``tested_until`` plus any late calibration extensions).  Rows for
    unknown boxes are ignored here; the caller owns the ``unknown_box`` finding.

    Total misalignment is the union of ``[valid_until, row.end_at)`` spans, so
    the expired-before-start idle wait is included.  The idle share is the
    part of that union not covered by any recorded count window at the site
    (the team was waiting with an expired box rather than counting).

    Returns ``{site: {"seconds", "idle_wait_seconds", "segments",
    "idle_segments", "event_ids", "boxes"}}`` where ``segments`` are the merged
    actual misalignment intervals and each carries its ``idle_seconds`` share.
    """
    gaps = defaultdict(list)
    count_windows = defaultdict(list)
    events = defaultdict(set)
    boxes = defaultdict(set)
    for row in rows:
        if row.get("activity") != "count":
            continue
        site = row["site"]
        count_windows[site].append((int(row["start_at"]), int(row["end_at"])))
        expiry = expiry_by_box.get(row["box"])
        if expiry is None:
            continue
        gap, _wait = row_misalignment(row, expiry)
        if gap is None:
            continue
        gaps[site].append(gap)
        events[site].add(row["event"])
        boxes[site].add(row["box"])

    report = {}
    for site in sorted(gaps):
        merged = merge_intervals(gaps[site])
        activity = merge_intervals(count_windows[site])
        idle_pieces = []
        for segment in merged:
            idle_pieces.extend(subtract_intervals(segment, activity))
        idle_merged = merge_intervals(idle_pieces)
        segments = []
        for start, end in merged:
            idle = intersect_length((start, end), idle_merged)
            segments.append({"start_at": start, "end_at": end,
                             "seconds": end - start, "idle_seconds": idle})
        report[site] = {
            "seconds": sum(end - start for start, end in merged),
            "idle_wait_seconds": sum(end - start for start, end in idle_merged),
            "segments": segments,
            "idle_segments": [{"start_at": start, "end_at": end, "seconds": end - start}
                              for start, end in idle_merged],
            "event_ids": sorted(events[site]),
            "boxes": sorted(boxes[site]),
        }
    return report


def effective_expiry(catalog, late_records):
    """Catalog validity extended by late calibration records (max wins)."""
    expiry = {box_id: int(box["tested_until"]) for box_id, box in catalog.items()}
    for record in late_records:
        box_id = record["box"]
        expiry[box_id] = max(expiry.get(box_id, 0), int(record["valid_until"]))
    return expiry
