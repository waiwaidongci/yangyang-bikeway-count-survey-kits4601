"""Connect measured operation evidence to incident reports and live decisions."""
from . import diagnostics, dispatches, inventory, observations
from . import counter_kits as rules
from . import reel_retention, recheck


def configure(db):
    inventory.configure(db)
    observations.configure(db)
    diagnostics.configure(db)
    dispatches.configure(db)
    reel_retention.configure(db)
    recheck.configure(db)


def stage(db, data):
    return inventory.stage(db, data, rules.asset)


def record(db, data):
    frame = observations.append(db, data, rules.measurement)
    return diagnostics.report(db, frame, rules.analyze)


def recommend(db, data):
    return dispatches.compose(db, data, rules)


ACTIONS = {
    "stage-counter-boxes": stage,
    "publish-survey-box-catalog": inventory.publish,
    "measure-survey-channel-usage": record,
    "recall-bikeway-count-kits": recommend,
    "release-survey-kit": dispatches.release,
    "inventory-history": inventory.history,
    "diagnose-incidents": diagnostics.review,
    "incident-history": diagnostics.events,
    "compare-invariant-residuals": diagnostics.drift,
    "list-inventory-incidents": diagnostics.open_by_inventory,
    "list-measurement-frames": observations.history,
    "list-measurement-streams": observations.streams,
    "inspect-measurements-at": observations.by_time,
    "compare-measurement-frames": observations.difference,
    "inspect-recommendation": dispatches.inspect,
    "inspect-release": dispatches.receipt_detail,
    "list-releases": dispatches.release_history,
    "plan-video-reel-retention": reel_retention.plan,
    "get-video-reel-plan": reel_retention.get_plan,
    "list-video-reel-plans": reel_retention.list_plans,
    "submit-late-calibration-records": recheck.submit_calibration,
    "generate-recheck-orders": recheck.generate_orders,
    "list-recheck-orders": recheck.list_orders,
    "get-recheck-generation": recheck.generation_report,
    **getattr(rules, "ACTIONS", {}),
}

REPLAY_ACTIONS = set()
