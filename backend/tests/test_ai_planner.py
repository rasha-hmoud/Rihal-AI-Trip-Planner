"""
Tests for the AI trip planner, run offline.

The places come from the same workbook that is uploaded to Firestore, and a
fake model stands in for OpenAI, so the tests need no keys or network.
"""

from datetime import datetime, timedelta

import pytest

import planner.ai_planner as ai_planner
from planner.ai_planner import PLAN_SCHEMA, plan_trip
from places_data import load_places_from_excel
from planner.rules_planner import is_open_for_visit

LODGING = (24.4672, 39.6111)  # near the Prophet's Mosque

# 2027-01-10 is a Sunday; 2027-01-15 is a Friday.
SUNDAY = datetime(2027, 1, 10, 9, 0)
FRIDAY = datetime(2027, 1, 15, 9, 0)


@pytest.fixture(scope="module")
def places():
    return load_places_from_excel()


@pytest.fixture(autouse=True)
def no_routing_api(monkeypatch):
    """Use straight-line travel estimates instead of calling openrouteservice."""

    def unavailable(_locations):
        raise RuntimeError("routing API not available in tests")

    monkeypatch.setattr(ai_planner, "build_route_cache", unavailable)
    monkeypatch.setattr("planner.rules_planner.build_route_cache", unavailable)


@pytest.fixture(autouse=True)
def no_embedding_api(monkeypatch):
    """Without a stand-in embedder, retrieval ranks by interest only (no OpenAI calls)."""

    def unavailable(_texts):
        raise RuntimeError("embeddings API not available in tests")

    monkeypatch.setattr("planner.retrieval.openai_embed", unavailable)


def fake_llm(plan):
    calls = []

    def llm(instructions, payload, schema):
        calls.append(payload)
        return plan

    llm.calls = calls
    return llm


def run(places, llm, start=SUNDAY, days=2, **kwargs):
    defaults = dict(
        places=places,
        user_preferences=["أماكن دينية", "مواقع تاريخية"],
        preferred_time="any",
        arrival_dt=start,
        departure_dt=start + timedelta(days=days),
        lodging_coordinates=LODGING,
        llm=llm,
    )
    defaults.update(kwargs)
    return plan_trip(**defaults)


def stops(result):
    return [stop for day in result["plan"].values() for stop in day]


def test_model_builds_the_plan_from_database_places(places):
    llm = fake_llm(
        {
            "days": [
                {
                    "date": "2027-01-10",
                    "stops": [
                        {"place_id": "P22", "start": "09:30", "reason": "بداية الرحلة من المسجد النبوي"},
                        {"place_id": "P13", "start": "11:30", "reason": "مسجد قباء قريب"},
                        {"place_id": "P09", "start": "13:15", "reason": "مسجد القبلتين بعد الظهر"},
                    ],
                },
                {
                    "date": "2027-01-11",
                    "stops": [{"place_id": "P15", "start": "08:30", "reason": "جبل أحد في الصباح الباكر"}],
                },
            ],
            "skipped": [],
            "summary": "رحلة يومين بين المساجد والمعالم التاريخية.",
        }
    )
    result = run(places, llm)

    assert result["planner_used"] == "ai"
    assert result["ai_summary"]
    assert [s["place_id"] for s in result["plan"]["2027-01-10"]] == ["P22", "P13", "P09"]
    assert [s["place_id"] for s in result["plan"]["2027-01-11"]] == ["P15"]
    assert all(s["planned_by"] == "ai" and s["reason"] for s in stops(result))


def test_schedule_respects_travel_time_and_opening_hours(places):
    llm = fake_llm(
        {
            "days": [
                {
                    "date": "2027-01-10",
                    "stops": [
                        {"place_id": "P22", "start": "09:00", "reason": "r"},
                        # Proposed too early: no time left to travel after P22.
                        {"place_id": "P15", "start": "10:00", "reason": "r"},
                    ],
                }
            ],
            "skipped": [],
            "summary": "",
        }
    )
    result = run(places, llm, user_preferences=["الكل"])
    by_id = {p["place_id"]: p for p in places}
    day = result["plan"]["2027-01-10"]

    previous_end = None
    for stop in day:
        start = datetime.combine(SUNDAY.date(), datetime.strptime(stop["start"], "%H:%M").time())
        end = datetime.combine(SUNDAY.date(), datetime.strptime(stop["end"], "%H:%M").time())
        assert is_open_for_visit(by_id[stop["place_id"]], start, end)[0]
        if previous_end is not None:
            assert start >= previous_end + timedelta(minutes=stop["estimated_travel_minutes"])
        previous_end = end

    # P15 was moved later than the model proposed, to leave room for travel.
    assert day[1]["start"] > "10:00"


def test_waits_for_a_place_to_open(places):
    # Al Marbad Farm (P12) opens at 16:30 on Sundays.
    llm = fake_llm(
        {
            "days": [{"date": "2027-01-10", "stops": [{"place_id": "P12", "start": "10:00", "reason": "r"}]}],
            "skipped": [],
            "summary": "",
        }
    )
    result = run(places, llm, user_preferences=["طبيعة"])
    assert result["plan"]["2027-01-10"][0]["start"] == "16:30"


def test_places_not_in_the_database_are_dropped(places):
    llm = fake_llm(
        {
            "days": [
                {
                    "date": "2027-01-10",
                    "stops": [
                        {"place_id": "P99", "start": "09:00", "reason": "made up"},
                        {"place_id": "Eiffel Tower", "start": "10:00", "reason": "made up"},
                        {"place_id": "P22", "start": "11:00", "reason": "real"},
                    ],
                }
            ],
            "skipped": [],
            "summary": "",
        }
    )
    result = run(places, llm)

    assert [s["place_id"] for s in stops(result)] == ["P22"]
    rejected = {r["place_id"]: r["reason_code"] for r in result["ai_rejected_stops"]}
    assert rejected == {"P99": "not_in_database", "Eiffel Tower": "not_in_database"}


def test_closed_place_is_rejected(places):
    # Dar Al Madinah Museum (P19) is closed on Fridays.
    llm = fake_llm(
        {
            "days": [
                {
                    "date": "2027-01-15",
                    "stops": [
                        {"place_id": "P19", "start": "11:00", "reason": "r"},
                        {"place_id": "P22", "start": "13:00", "reason": "r"},
                    ],
                }
            ],
            "skipped": [],
            "summary": "",
        }
    )
    result = run(places, llm, start=FRIDAY, user_preferences=["الكل"])

    assert "P19" not in result["scheduled_place_ids"]
    p19 = next(u for u in result["unscheduled_places"] if u["place_id"] == "P19")
    assert p19["reason_codes"] == ["closed"]


def test_payload_contains_only_relevant_database_places(places):
    llm = fake_llm({"days": [], "skipped": [], "summary": ""})
    run(places, llm, user_preferences=["أماكن دينية"], selected_place_ids=None)

    payload = llm.calls[0]
    ids = {p["place_id"] for p in payload["places"]}
    db_ids = {p["place_id"] for p in places}
    assert ids <= db_ids
    assert {"P05", "P09", "P13", "P22"} <= ids  # religious places
    assert "P21" not in ids  # a mall does not match a religious-only trip
    assert set(payload["places"][0]["opening_hours"]) == {"2027-01-10", "2027-01-11"}


def test_must_include_places_are_sent_and_reported(places):
    llm = fake_llm(
        {
            "days": [{"date": "2027-01-10", "stops": [{"place_id": "P02", "start": "10:00", "reason": "r"}]}],
            "skipped": [{"place_id": "P21", "reason": "لا يتسع الوقت"}],
            "summary": "",
        }
    )
    result = run(places, llm, selected_place_ids=["P02", "P21"])

    assert llm.calls[0]["trip"]["must_include"] == ["P02", "P21"]
    assert {p["place_id"] for p in llm.calls[0]["places"]} == {"P02", "P21"}
    p21 = next(u for u in result["unscheduled_places"] if u["place_id"] == "P21")
    assert p21["reason"] == "لا يتسع الوقت"


def test_falls_back_to_rules_when_the_model_fails(places):
    def broken(*_):
        raise TimeoutError("model timed out")

    result = run(places, broken)
    assert result["planner_used"] == "rules"
    assert result["ai_fallback_reason"] == "llm_error: TimeoutError"
    assert result["scheduled_place_ids"]


def test_falls_back_to_rules_when_nothing_valid_is_returned(places):
    llm = fake_llm(
        {"days": [{"date": "2027-01-10", "stops": [{"place_id": "P99", "start": "09:00", "reason": "r"}]}],
         "skipped": [], "summary": ""}
    )
    result = run(places, llm)
    assert result["planner_used"] == "rules"
    assert result["ai_fallback_reason"] == "ai_plan_empty_after_validation"


def test_rules_mode_skips_the_model(places):
    llm = fake_llm({"days": [], "skipped": [], "summary": ""})
    result = run(places, llm, mode="rules")
    assert result["planner_used"] == "rules"
    assert llm.calls == []


def test_accepts_datetimes_with_a_utc_offset(places):
    from zoneinfo import ZoneInfo

    llm = fake_llm(
        {"days": [{"date": "2027-01-10", "stops": [{"place_id": "P22", "start": "10:00", "reason": "r"}]}],
         "skipped": [], "summary": ""}
    )
    start = SUNDAY.replace(tzinfo=ZoneInfo("Asia/Riyadh"))
    result = run(places, llm, start=start)
    assert result["scheduled_place_ids"] == ["P22"]


def test_schema_is_valid_for_strict_structured_output():
    def check(node):
        if node.get("type") == "object":
            assert node["additionalProperties"] is False
            assert set(node["required"]) == set(node["properties"])
            for child in node["properties"].values():
                check(child)
        if node.get("type") == "array":
            check(node["items"])

    check(PLAN_SCHEMA)
