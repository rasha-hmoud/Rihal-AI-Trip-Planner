"""The evaluation harness runs end to end with a stand-in model and embedder."""

import json
import os

import pytest

import planner.ai_planner as ai_planner
from evals.run_eval import HERE, run
from places_data import load_places_from_excel


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def unavailable(*_):
        raise RuntimeError("not available in tests")

    monkeypatch.setattr(ai_planner, "build_route_cache", unavailable)
    monkeypatch.setattr("planner.rules_planner.build_route_cache", unavailable)


def first_candidates_llm(instructions, payload, schema):
    """Plans the three most relevant open candidates on the first day."""
    day = payload["trip"]["dates"][0]
    picks = [p for p in payload["places"] if p["opening_hours"][day] != "closed"][:3]
    return {
        "days": [{"date": day, "stops": [
            {"place_id": p["place_id"], "start": "09:00", "reason": "r"} for p in picks
        ]}],
        "skipped": [],
        "summary": "",
    }


def test_eval_runs_every_scenario_for_both_planners():
    with open(os.path.join(HERE, "scenarios.json"), encoding="utf-8") as f:
        scenarios = json.load(f)
    places = load_places_from_excel()
    flat_embed = lambda texts: [[1.0, 0.0] for _ in texts]  # noqa: E731

    for planner in ("rules", "ai"):
        rows = run(planner, scenarios, places, llm=first_candidates_llm, embed=flat_embed)
        assert [r["scenario"] for r in rows] == [s["name"] for s in scenarios]
        assert all(r["stops"] > 0 for r in rows)
        assert {r["planner"] for r in rows} == {planner}
