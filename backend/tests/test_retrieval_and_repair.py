"""
Tests for semantic retrieval (RAG) and the validate-and-repair loop, offline.

A keyword-based stand-in embedder replaces the embeddings API so similarity is
deterministic, and a scripted stand-in model replaces the LLM.
"""

from datetime import datetime, timedelta

import pytest

import planner.ai_planner as ai_planner
from planner.ai_planner import plan_trip
from planner.retrieval import PlaceIndex
from places_data import load_places_from_excel

LODGING = (24.4672, 39.6111)
SUNDAY = datetime(2027, 1, 10, 9, 0)
FRIDAY = datetime(2027, 1, 15, 9, 0)

# Concept dimensions for the stand-in embedder.
CONCEPTS = [
    ("مقهى", "قهوة", "cafe", "coffee", "كوفي"),
    ("طبيعة", "مزرعة", "nature", "farm", "طيور", "حديقة"),
    ("ديني", "مسجد", "mosque", "صلاة"),
    ("متحف", "museum", "معرض"),
    ("تسوق", "مول", "mall", "shopping"),
    ("مطعم", "restaurant", "أكل", "مأكولات"),
]


def keyword_embed(texts):
    vectors = []
    for text in texts:
        lowered = text.lower()
        vectors.append([sum(lowered.count(k) for k in words) + 0.01 for words in CONCEPTS])
    return vectors


@pytest.fixture(scope="module")
def places():
    return load_places_from_excel()


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def unavailable(*_):
        raise RuntimeError("not available in tests")

    monkeypatch.setattr(ai_planner, "build_route_cache", unavailable)
    monkeypatch.setattr("planner.rules_planner.build_route_cache", unavailable)
    monkeypatch.setattr("planner.retrieval.openai_embed", unavailable)


def scripted_llm(*plans):
    """Returns the given plans in order, one per call, and records every payload."""
    calls = []

    def llm(instructions, payload, schema):
        calls.append({"instructions": instructions, "payload": payload})
        return plans[min(len(calls) - 1, len(plans) - 1)]

    llm.calls = calls
    return llm


def plan_with(places, llm, start=SUNDAY, days=2, **kwargs):
    args = dict(
        places=places,
        user_preferences=["أماكن دينية"],
        preferred_time="any",
        arrival_dt=start,
        departure_dt=start + timedelta(days=days),
        lodging_coordinates=LODGING,
        llm=llm,
        embed=keyword_embed,
    )
    args.update(kwargs)
    return plan_trip(**args)


EMPTY = {"days": [], "skipped": [], "summary": ""}


# ------------------------------------------------------------------
# Retrieval
# ------------------------------------------------------------------


def test_request_text_brings_in_matching_places_beyond_the_interest_chips(places):
    llm = scripted_llm(EMPTY)
    plan_with(places, llm, request_text="بعد الزيارة أبغى مقهى أشرب فيه قهوة")

    candidates = {p["place_id"]: p for p in llm.calls[0]["payload"]["places"]}
    # Cafes do not match the "religious" chip, but they match the request.
    assert {"P17", "P18"} <= set(candidates)
    assert candidates["P17"]["semantic_match"] > candidates["P22"]["semantic_match"]


def test_hybrid_relevance_ranks_the_best_match_first(places):
    llm = scripted_llm(EMPTY)
    plan_with(places, llm, user_preferences=["طبيعة"], request_text="مزرعة طبيعة وطيور للعائلة")

    ranked = llm.calls[0]["payload"]["places"]
    assert ranked[0]["place_id"] == "P12"  # Al Marbad Farm: nature chip + request
    relevances = [p["relevance"] for p in ranked]
    assert relevances == sorted(relevances, reverse=True)


def test_retrieval_falls_back_to_interest_only_when_embeddings_fail(places):
    def broken_embed(_texts):
        raise TimeoutError

    llm = scripted_llm(
        {"days": [{"date": "2027-01-10", "stops": [{"place_id": "P22", "start": "10:00", "reason": "r"}]}],
         "skipped": [], "summary": ""}
    )
    result = plan_with(places, llm, embed=broken_embed, request_text="قهوة")

    assert result["planner_used"] == "ai"
    assert result["ai_meta"]["retrieval"] == "interest_only"
    assert result["ai_meta"]["retrieval_error"] == "TimeoutError"


def test_vector_cache_only_embeds_new_or_changed_places(places, tmp_path):
    calls = []

    def counting_embed(texts):
        calls.append(len(texts))
        return keyword_embed(texts)

    cache = tmp_path / "embeddings.json"
    PlaceIndex(counting_embed, cache_path=str(cache)).build(places)
    assert calls == [len(places)]

    PlaceIndex(counting_embed, cache_path=str(cache)).build(places)
    assert calls == [len(places)]  # everything came from the cache

    changed = [dict(p) for p in places]
    changed[0]["description"] = "وصف جديد"
    PlaceIndex(counting_embed, cache_path=str(cache)).build(changed)
    assert calls == [len(places), 1]


# ------------------------------------------------------------------
# Validate and repair
# ------------------------------------------------------------------


def test_model_repairs_its_plan_from_validator_feedback(places):
    first = {
        "days": [{"date": "2027-01-15", "stops": [
            {"place_id": "P19", "start": "11:00", "reason": "متحف"},   # closed on Fridays
            {"place_id": "P22", "start": "14:00", "reason": "المسجد النبوي"},
        ]}],
        "skipped": [], "summary": "",
    }
    repaired = {
        "days": [{"date": "2027-01-15", "stops": [
            {"place_id": "P02", "start": "13:00", "reason": "متحف السيرة بدل دار المدينة"},
            {"place_id": "P22", "start": "15:00", "reason": "المسجد النبوي"},
        ]}],
        "skipped": [{"place_id": "P19", "reason": "مغلق يوم الجمعة"}], "summary": "خطة الجمعة",
    }
    llm = scripted_llm(first, repaired)
    result = plan_with(places, llm, start=FRIDAY, days=1, user_preferences=["الكل"])

    assert [s["place_id"] for s in result["plan"]["2027-01-15"]] == ["P02", "P22"]
    assert result["ai_meta"]["llm_calls"] == 2
    assert result["ai_meta"]["repair_rounds"] == 1
    assert result["ai_meta"]["rejected_first_pass"] == 1
    assert result["ai_meta"]["rejected_final"] == 0

    repair_call = llm.calls[1]
    assert repair_call["payload"]["previous_plan"] == first
    problem = repair_call["payload"]["problems"][0]
    assert problem["place_id"] == "P19" and problem["problem"] == "closed"
    assert "2027-01-15" in problem["detail"]


def test_a_worse_repair_is_discarded(places):
    good = {"days": [{"date": "2027-01-10", "stops": [
        {"place_id": "P22", "start": "09:30", "reason": "r"},
        {"place_id": "P99", "start": "12:00", "reason": "made up"},
    ]}], "skipped": [], "summary": "first"}
    worse = {"days": [{"date": "2027-01-10", "stops": [
        {"place_id": "P98", "start": "09:30", "reason": "made up"},
    ]}], "skipped": [], "summary": "worse"}
    result = plan_with(places, scripted_llm(good, worse))

    assert result["scheduled_place_ids"] == ["P22"]
    assert result["ai_summary"] == "first"


def test_missing_must_include_place_triggers_a_repair(places):
    first = {"days": [{"date": "2027-01-10", "stops": [{"place_id": "P22", "start": "09:30", "reason": "r"}]}],
             "skipped": [], "summary": ""}
    fixed = {"days": [{"date": "2027-01-10", "stops": [
        {"place_id": "P22", "start": "09:30", "reason": "r"},
        {"place_id": "P13", "start": "11:30", "reason": "r"},
    ]}], "skipped": [], "summary": ""}
    llm = scripted_llm(first, fixed)
    result = plan_with(places, llm, selected_place_ids=["P22", "P13"])

    assert llm.calls[1]["payload"]["problems"] == [
        {"place_id": "P13", "problem": "must_include_missing",
         "detail": "P13 is in trip.must_include but is neither scheduled nor in `skipped`."}
    ]
    assert result["scheduled_place_ids"] == ["P13", "P22"]


def test_valid_plan_needs_no_repair(places):
    llm = scripted_llm(
        {"days": [{"date": "2027-01-10", "stops": [{"place_id": "P22", "start": "10:00", "reason": "r"}]}],
         "skipped": [], "summary": ""}
    )
    result = plan_with(places, llm)
    assert len(llm.calls) == 1
    assert result["ai_meta"]["repair_rounds"] == 0
