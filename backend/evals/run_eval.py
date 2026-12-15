"""
Evaluates the trip planner on fixed scenarios and reports plan-quality metrics.

    python evals/run_eval.py --planner ai      # LLM planner (needs OPENAI_API_KEY)
    python evals/run_eval.py --planner rules   # rule-based baseline
    python evals/run_eval.py --planner both    # side by side

Places come from rihal_places_FINAL_v1.xlsx, the same data that is loaded into
Firestore. Results are printed and saved to evals/results/<planner>.json.

Metrics per scenario
    stops               visits in the final plan
    must_include        share of must-visit places that made it into the plan
    interest_match      share of stops that match the visitor's interest chips
    outdoor_midday      outdoor visits overlapping 11:00 to 16:00 (should be 0)
    avg_travel_min      average travel time per leg
    idle_min_per_day    waiting time between stops, beyond travel, per day
    rejected_first      stops the validator rejected in the model's first plan
    hallucinated        stops with a place that is not in the database (first plan)
    repairs / llm_calls repair rounds and model calls used
    fallback            set when the rule-based planner had to take over
    latency_ms          end-to-end planning time
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND = os.path.dirname(HERE)
sys.path.insert(0, BACKEND)

from llm.ai_planner import plan_trip  # noqa: E402
from places_excel import load_places_from_excel  # noqa: E402
from rahhal_rules_dynamic import preference_score  # noqa: E402

LODGING = (24.4672, 39.6111)  # near the Prophet's Mosque


def _minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def plan_metrics(result: dict, scenario: dict, places_by_id: dict) -> dict:
    stops_by_day = result.get("plan", {})
    stops = [s for day in stops_by_day.values() for s in day]
    interests = scenario.get("interests", [])
    selected = scenario.get("selected_place_ids", [])
    meta = result.get("ai_meta") or {}

    matching = [
        s for s in stops
        if "الكل" in interests or preference_score(places_by_id[s["place_id"]], interests) > 0
    ]
    outdoor_midday = [
        s for s in stops
        if places_by_id[s["place_id"]].get("is_outdoor")
        and _minutes(s["start"]) < 16 * 60 and _minutes(s["end"]) > 11 * 60
    ]
    travel = [s.get("estimated_travel_minutes") or 0 for s in stops]

    idle, active_days = 0, 0
    for day in stops_by_day.values():
        if not day:
            continue
        active_days += 1
        for previous, following in zip(day, day[1:]):
            gap = _minutes(following["start"]) - _minutes(previous["end"])
            idle += max(0, gap - (following.get("estimated_travel_minutes") or 0))

    rejected_first = meta.get("rejected_first_pass", 0)
    return {
        "scenario": scenario["name"],
        "planner": result.get("planner_used"),
        "stops": len(stops),
        "must_include": (
            round(len(set(selected) & set(result.get("scheduled_place_ids", []))) / len(selected), 2)
            if selected else None
        ),
        "interest_match": round(len(matching) / len(stops), 2) if stops else None,
        "outdoor_midday": len(outdoor_midday),
        "avg_travel_min": round(sum(travel) / len(travel), 1) if travel else None,
        "idle_min_per_day": round(idle / active_days) if active_days else None,
        "rejected_first": rejected_first,
        "hallucinated": meta.get("hallucinated_first_pass", 0),
        "repairs": meta.get("repair_rounds", 0),
        "llm_calls": meta.get("llm_calls", 0),
        "fallback": result.get("ai_fallback_reason"),
        "latency_ms": meta.get("latency_ms"),
    }


def run(planner: str, scenarios: list[dict], places: list[dict], llm=None, embed=None) -> list[dict]:
    by_id = {p["place_id"]: p for p in places}
    rows = []
    for scenario in scenarios:
        result = plan_trip(
            places=places,
            user_preferences=scenario.get("interests", []),
            preferred_time=scenario.get("preferred_time", "any"),
            arrival_dt=datetime.fromisoformat(scenario["start"]),
            departure_dt=datetime.fromisoformat(scenario["end"]),
            lodging_coordinates=LODGING,
            selected_place_ids=scenario.get("selected_place_ids"),
            transport_mode=scenario.get("transport_mode", "auto"),
            request_text=scenario.get("request_text", ""),
            mode=planner,
            llm=llm,
            embed=embed,
        )
        rows.append(plan_metrics(result, scenario, by_id))
    return rows


def print_table(rows: list[dict]) -> None:
    columns = ["scenario", "planner", "stops", "must_include", "interest_match", "outdoor_midday",
               "avg_travel_min", "idle_min_per_day", "rejected_first", "hallucinated", "repairs", "fallback"]
    widths = {c: max(len(c), *(len(str(r.get(c))) for r in rows)) for c in columns}
    print("  ".join(c.ljust(widths[c]) for c in columns))
    for r in rows:
        print("  ".join(str(r.get(c)).ljust(widths[c]) for c in columns))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--planner", choices=["ai", "rules", "both"], default="both")
    args = parser.parse_args()

    with open(os.path.join(HERE, "scenarios.json"), encoding="utf-8") as f:
        scenarios = json.load(f)
    places = load_places_from_excel()

    planners = ["rules", "ai"] if args.planner == "both" else [args.planner]
    os.makedirs(os.path.join(HERE, "results"), exist_ok=True)
    for planner in planners:
        rows = run(planner, scenarios, places)
        print(f"\n=== {planner} ===")
        print_table(rows)
        with open(os.path.join(HERE, "results", f"{planner}.json"), "w", encoding="utf-8") as f:
            json.dump(rows, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
