#!/usr/bin/env python3
"""Play the canonical 2026-12-09 review scenario and print the operator report.

Usage:
    python3 tools/review_report.py [--db state/review-demo.sqlite3]

The script is a thin reporter over the same actions and fixture used by the
regression tests; it does not compute any numbers itself.
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from service.application import Application  # noqa: E402
from service.domain.workflow import ACTIONS, REPLAY_ACTIONS, configure  # noqa: E402
from service.scenario import load_steps, play  # noqa: E402

SCENARIO = ROOT / "fixtures" / "review_scenario.json"


def section(title):
    print("\n" + "=" * 72)
    print(title)
    print("=" * 72)


def print_diagnosis(measure):
    section("一、诊断接口：按站实际失准秒数（含过期后空等）")
    details = measure.get("station_misalignment", {})
    print(f"{'站点':<16}{'失准秒':>8}{'其中空等':>10}  失准区间(UTC偏移秒)")
    for site, seconds in sorted(measure["station_misalignment_seconds"].items()):
        info = details[site]
        spans = ", ".join(f"[{s['start_at']}, {s['end_at']})={s['seconds']}s"
                          + (f"(空等{s['idle_seconds']})" if s.get("idle_seconds") else "")
                          for s in info["segments"])
        print(f"{site:<16}{seconds:>8}{info['idle_wait_seconds']:>10}  {spans}")
    print(f"\n诊断发现总数 incident_count={measure['incident_count']}；"
          f"按规则汇总 residuals_by_rule={json.dumps(measure['residuals_by_rule'], ensure_ascii=False, sort_keys=True)}")


def print_tiers(plan):
    section("二、库容逐档报数（每档均为该预算下的全局最优，整卷选择）")
    print(f"{'库容档MB':>10}{'最多补秒':>10}{'占用MB':>8}{'剩余MB':>8}{'卷数':>6}  选定卷")
    for row in plan["tier_table"]:
        print(f"{row['budget_mb']:>10}{row['max_recovered_seconds']:>10}{row['used_mb']:>8}"
              f"{row['free_mb']:>8}{row['reel_count']:>6}  {','.join(row['selected_reel_ids'])}")
    print("\n相邻档代价（边际）：")
    for delta in plan["tier_deltas"]:
        print(f"  {delta['from_budget_mb']}->{delta['to_budget_mb']}MB："
              f"补秒 +{delta['recovered_seconds_delta']}，占用 +{delta['used_mb_delta']}MB，"
              f"上档选卷 {','.join(delta['next_selected_reel_ids'])}")


def print_selection(plan):
    section("三、实际库容决策：留哪些卷，代价是什么")
    rec = plan["recommended"]
    print(f"实际库容 {plan['capacity_mb']}MB；选定 {', '.join(plan['selected_reel_ids'])}；"
          f"整存 {plan['used_mb']}MB，剩余 {plan['free_mb']}MB。")
    print(f"缺口合计 {plan['total_gap_seconds']}s；单站上限合计 {plan['cap_total_seconds']}s；"
          f"最多可补 {plan['max_recovered_seconds']}s。")
    print(f"\n{'站点':<16}{'缺口s':>8}{'上限s':>8}{'覆盖s':>8}{'承认s':>8}{'未覆盖s':>10}")
    for station in rec["per_station"]:
        label = station.get("label") or ""
        print(f"{station['site'] + ('(' + label + ')' if label else ''):<16}"
              f"{station['gap_seconds']:>8}{station['gap_cap_seconds']:>8}"
              f"{station['covered_seconds']:>8}{station['credited_seconds']:>8}"
              f"{station['uncovered_gap_seconds']:>10}")
    print("\n卷账（contribution=对决策补秒的归因；redundancy=未留卷若追加的边际）：")
    print(f"{'卷':<6}{'大小MB':>8}{'留存':>6}{'单独可贡献':>12}{'归因秒':>8}{'追加边际':>8}  说明")
    for entry in plan["cost_account"]:
        print(f"{entry['reel_id']:<6}{entry['size_mb']:>8}{('是' if entry['kept'] else '否'):>6}"
              f"{entry['standalone_credited_seconds']:>12}{entry['contribution_seconds']:>8}"
              f"{entry['redundancy_marginal_seconds']:>8}  {entry.get('label') or ''}")
    print("\n代价说明：")
    for note in plan["cost_notes"]:
        print(f"  - {note}")
    if plan["uncovered_gaps"]:
        print("\n选卷未覆盖的缺口（照报）：")
        for gap in plan["uncovered_gaps"]:
            print(f"  - {gap['site']} [{gap['start_at']}, {gap['end_at']}) {gap['seconds']}s")


def print_recheck(gen, listing):
    section("四、晚到校准补入后：复点单只派留存卷里仍失准的片段")
    print(f"晚到记录：{', '.join(gen['late_record_ids']) or '无'}")
    print(f"原缺口 {gen['original_gap_seconds']}s；晚到校准愈合 {gen['healed_seconds']}s；"
          f"仍失准 {gen['still_misaligned_seconds']}s。")
    print(f"复点单 {gen['order_count']} 张，派单秒数合计 {gen['order_seconds']}s"
          f"（查询接口 count={listing['count']}）：")
    for order in gen["orders"]:
        print(f"  - {order['order_id']}  {order['station']} [{order['start_at']}, {order['end_at']}) "
              f"{order['seconds']}s  留存卷={','.join(order['reel_ids'])}")
    print(f"\n丢掉的缺口照报：{gen['dropped_gap_count']} 段、共 {gen['dropped_gap_seconds']}s（不派单）：")
    for gap in gen["dropped_gaps"]:
        print(f"  - {gap['station']} [{gap['start_at']}, {gap['end_at']}) {gap['seconds']}s  "
              f"原因={gap['reason']}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=str(ROOT / "state" / "review-demo.sqlite3"))
    args = parser.parse_args(argv)
    db_path = Path(args.db)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        target = Path(str(db_path) + suffix)
        if target.exists():
            target.unlink()

    app = Application(db_path, configure, ACTIONS, REPLAY_ACTIONS)
    played = play(app, load_steps(SCENARIO))
    by_action = {entry["action"]: entry["result"] for entry in played["steps"]}
    print(f"场景步骤全部通过：{played['passed']} 步；数据库：{db_path}")
    print_diagnosis(by_action["measure-survey-channel-usage"])
    print_tiers(by_action["plan-video-reel-retention"])
    print_selection(by_action["plan-video-reel-retention"])
    listing = app.dispatch("list-recheck-orders",
                           {"plan_id": "retention-20261209", "limit": 50})[0]
    print_recheck(by_action["generate-recheck-orders"], listing)
    section("完成")
    print("接口：POST /v1/actions/plan-video-reel-retention、"
          "POST /v1/actions/submit-late-calibration-records、"
          "POST /v1/actions/generate-recheck-orders；"
          "GET /v1/recheck-orders?plan_id=retention-20261209")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
