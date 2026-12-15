"""The API and web app, run without Firebase (places come from the workbook)."""

import pytest
from fastapi.testclient import TestClient

import main
import planner.ai_planner as ai_planner


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def unavailable(*_):
        raise RuntimeError("not available in tests")

    monkeypatch.setattr(ai_planner, "build_route_cache", unavailable)
    monkeypatch.setattr("planner.rules_planner.build_route_cache", unavailable)
    monkeypatch.setattr("planner.retrieval.openai_embed", unavailable)
    monkeypatch.setattr(
        ai_planner,
        "openai_llm",
        lambda instructions, payload, schema: {
            "days": [{"date": "2027-01-10", "stops": [{"place_id": "P22", "start": "09:30", "reason": "r"}]}],
            "skipped": [],
            "summary": "s",
        },
    )


client = TestClient(main.app)

TRIP = {
    "start_datetime": "2027-01-10T09:00:00",
    "end_datetime": "2027-01-11T00:00:00",
    "user_location": {"lat": 24.4672, "lng": 39.6111},
    "interests": ["أماكن دينية"],
}


def test_web_app_is_served():
    response = client.get("/")
    assert response.status_code == 200
    assert "Plan my trip" in response.text


def test_places_come_from_the_workbook_without_firebase():
    assert main.db is None
    assert client.get("/places").json()["count"] == 23


def test_planner_uses_the_ai_by_default():
    data = client.post("/planner", json=TRIP).json()
    assert data["planner_used"] == "ai"
    assert data["plan"]["2027-01-10"][0]["place_id"] == "P22"
    assert data["ai_meta"]["llm_calls"] == 1


def test_planner_rules_mode():
    data = client.post("/planner", json={**TRIP, "planner_mode": "rules"}).json()
    assert data["planner_used"] == "rules"
    assert data["scheduled_place_ids"]


def test_departure_must_be_after_arrival():
    bad = {**TRIP, "end_datetime": "2027-01-09T00:00:00"}
    assert client.post("/planner", json=bad).status_code == 400
