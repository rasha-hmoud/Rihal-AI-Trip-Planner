"""
AI trip planner: retrieval-augmented generation with a validate-and-repair loop.

The language model builds the itinerary itself, using only the places stored
in Rihal's database (the Firestore `places` collection):

    1. Retrieve   rank the places for this visitor with hybrid search:
                  semantic similarity between the visitor's request and each
                  place's description (embeddings, cosine), blended with the
                  rule-based interest score; drop places closed all trip
    2. Generate   the model picks the places, the day, the order and a reason
                  for each stop, as JSON constrained by a strict schema
    3. Validate   every stop is checked against the database, opening hours
                  and real travel times; unknown places are dropped, times are
                  shifted to leave room for travel, impossible visits rejected
    4. Repair     the validator's findings go back to the model, which returns
                  a corrected plan; the better of the two plans is kept
    5. Fallback   if the model is unavailable or nothing usable survives, the
                  rule-based planner builds the plan

The result has the same shape as `recommend_and_plan()`, so /planner callers
do not change.
"""

from __future__ import annotations

import json
import math
import os
import time as clock
from datetime import date as date_cls
from datetime import datetime, time, timedelta
from typing import Callable
from zoneinfo import ZoneInfo

from llm.place_retrieval import EmbedFunction, semantic_scores
from rahhal_rules_dynamic import (
    PLANNING_WINDOWS,
    WEEKDAYS_AR,
    build_free_time_gaps,
    choose_transport_option,
    get_coordinates,
    get_routing_options,
    get_visit_duration_minutes,
    haversine_km,
    is_open_for_visit,
    normalize_preferred_time,
    parse_hhmm,
    preference_score,
    recommend_and_plan,
)
from services.routing_service import build_route_cache

RIYADH = ZoneInfo("Asia/Riyadh")

MAX_CANDIDATES = 40

SEMANTIC_TOP_K = 8          # places the request alone can bring into the candidates
SEMANTIC_WEIGHT = 0.5       # share of semantic similarity in the hybrid score

MAX_REPAIR_ROUNDS = 1

DEFAULT_MODEL = "gpt-6-luna"

LLMFunction = Callable[[str, dict, dict], dict]


# ============================================================
# Output schema the model must follow
# ============================================================

PLAN_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "days": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "date": {"type": "string", "description": "YYYY-MM-DD, one of trip.dates"},
                    "stops": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {
                                "place_id": {"type": "string"},
                                "start": {"type": "string", "description": "HH:MM, 24-hour"},
                                "reason": {"type": "string"},
                            },
                            "required": ["place_id", "start", "reason"],
                        },
                    },
                },
                "required": ["date", "stops"],
            },
        },
        "skipped": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "place_id": {"type": "string"},
                    "reason": {"type": "string"},
                },
                "required": ["place_id", "reason"],
            },
        },
        "summary": {"type": "string"},
    },
    "required": ["days", "skipped", "summary"],
}


INSTRUCTIONS = """
You are the trip planner of Rihal, a tourism app for Al-Madinah Al-Munawwarah.
Build a day-by-day itinerary for the visitor described in `trip`, using ONLY
the places listed in `places`. They come from Rihal's own database and are
ordered by `relevance` to this visitor (highest first).

Hard rules:
- Use only place_id values that appear in `places`. Never invent a place.
- Use each place at most once.
- Every stop must fit inside trip.daily_window on its date and must not start
  before trip.start_datetime on the first day.
- The place must be open for the whole visit (start + visit_minutes) according
  to its opening_hours for that date. "closed" means closed all day.
- Leave time to travel between consecutive stops and from trip.start_location
  to the first stop of each day. Estimate it from the coordinates: walking
  (about 5 km/h) for up to 1.5 km, driving (about 25 km/h) beyond that, plus
  5 minutes. If trip.transport_mode is "walking" or "driving", use that mode.
- Include every place in trip.must_include if it can fit. If one cannot fit,
  put it in `skipped` with the reason.

Planning guidance:
- Follow trip.request (the visitor's own words) and trip.interests.
- Prefer places with higher relevance, but keep the day practical.
- Group places that are close to each other on the same day and avoid
  crossing the city back and forth.
- Avoid outdoor places (is_outdoor = true) between 11:00 and 16:00.
- Mix categories within a day instead of repeating the same type.
- Put restaurants and cafes at meal or break times (lunch 12:00 to 15:00,
  dinner 19:00 to 22:00), at most one per meal.
- A comfortable day is better than a crowded one.

Output:
- `reason`: one short sentence in trip.language on why this stop fits here.
- `skipped`: relevant places you left out, each with a short reason in
  trip.language.
- `summary`: two or three sentences in trip.language describing the plan.
""".strip()


REPAIR_INSTRUCTIONS = (
    INSTRUCTIONS
    + """

Your previous plan is in `previous_plan`. Rihal's validator checked it against
the database, opening hours and real travel times and found the problems in
`problems`. Return a corrected, complete plan: fix or replace every stop that
has a problem, keep the stops that had none, and follow all the rules above."""
)


# ============================================================
# LLM client
# ============================================================


def openai_llm(instructions: str, payload: dict, schema: dict) -> dict:
    """Calls OpenAI with a strict JSON schema and returns the parsed plan."""
    from openai import OpenAI  # imported here so the module loads without the SDK configured

    client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
    response = client.responses.create(
        model=os.getenv("OPENAI_PLANNER_MODEL", DEFAULT_MODEL),
        instructions=instructions,
        input=json.dumps(payload, ensure_ascii=False),
        text={
            "format": {
                "type": "json_schema",
                "name": "rihal_trip_plan",
                "schema": schema,
                "strict": True,
            }
        },
    )
    return json.loads(response.output_text)


# ============================================================
# Helpers
# ============================================================


def to_local_naive(value: datetime) -> datetime:
    """Requests may carry a UTC offset; the planner works in Riyadh local time."""
    if value.tzinfo is not None:
        return value.astimezone(RIYADH).replace(tzinfo=None)
    return value


def trip_dates(arrival_dt: datetime, departure_dt: datetime) -> list[date_cls]:
    """Days the visitor can tour: arrival day up to the day before checkout."""
    dates, day = [], arrival_dt.date()
    while day < departure_dt.date():
        dates.append(day)
        day += timedelta(days=1)
    return dates


def hours_on(place: dict, day: date_cls):
    """Opening hours of a place on one date, as the model sees them."""
    day_data = (place.get("opening_hours") or {}).get(WEEKDAYS_AR[day.weekday()])
    if not day_data:
        return "unknown"
    intervals = [
        f"{i['open']}-{i['close']}" for i in day_data.get("intervals", []) if i.get("open") and i.get("close")
    ]
    return intervals or "closed"


def closed_all_trip(place: dict, dates: list[date_cls]) -> bool:
    return bool(dates) and all(hours_on(place, d) == "closed" for d in dates)


def _min_max(values: dict[str, float]) -> dict[str, float]:
    if not values:
        return {}
    lo, hi = min(values.values()), max(values.values())
    span = hi - lo
    return {k: ((v - lo) / span if span else 1.0) for k, v in values.items()}


# ============================================================
# 1. Retrieve: hybrid ranking of database places
# ============================================================


def build_candidates(
    places,
    user_preferences,
    lodging_coordinates,
    dates,
    selected_place_ids=None,
    visited_place_ids=None,
    semantic=None,
    max_candidates=MAX_CANDIDATES,
):
    """Return (catalog for the model, places by id, places closed for the whole trip).

    `semantic` maps place_id -> cosine similarity to the visitor's request. When
    it is given, the ranking blends it with the interest score, and the top
    semantic matches are kept even if no interest chip matches them.
    """
    selected = set(selected_place_ids or [])
    visited = set(visited_place_ids or [])
    semantic = semantic or {}

    semantic_norm = _min_max(semantic)
    semantic_top = set(sorted(semantic, key=semantic.get, reverse=True)[:SEMANTIC_TOP_K])

    pool = []
    for place in places:
        place_id = place.get("place_id")
        coords = get_coordinates(place)
        if not place_id or coords is None or place_id in visited:
            continue
        if selected and place_id not in selected:
            continue
        interest = preference_score(place, user_preferences)
        relevant = bool(selected) or not user_preferences or interest > 0 or place_id in semantic_top
        if relevant:
            pool.append((place, interest, coords))

    interest_norm = _min_max({p["place_id"]: i for p, i, _ in pool})

    ranked, closed = [], []
    for place, interest, coords in pool:
        place_id = place["place_id"]
        if closed_all_trip(place, dates):
            closed.append(place)
            continue
        if semantic_norm:
            relevance = (1 - SEMANTIC_WEIGHT) * interest_norm.get(place_id, 0.0) + SEMANTIC_WEIGHT * semantic_norm.get(
                place_id, 0.0
            )
        else:
            relevance = interest_norm.get(place_id, 0.0)
        distance = haversine_km(lodging_coordinates, coords) if lodging_coordinates else 0.0
        ranked.append((relevance, -distance, place, distance, interest))

    ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
    ranked = ranked[:max_candidates]

    catalog, by_id = [], {}
    for relevance, _, place, distance, interest in ranked:
        place_id = place["place_id"]
        lat, lng = get_coordinates(place)
        by_id[place_id] = place
        entry = {
            "place_id": place_id,
            "name_ar": place.get("name_ar"),
            "name_en": place.get("name_en"),
            "category": place.get("category"),
            "description": place.get("description"),
            "is_outdoor": bool(place.get("is_outdoor")),
            "visit_minutes": get_visit_duration_minutes(place),
            "relevance": round(relevance, 3),
            "interest_match": round(interest, 2),
            "lat": round(lat, 5),
            "lng": round(lng, 5),
            "distance_from_start_km": round(distance, 2),
            "opening_hours": {d.isoformat(): hours_on(place, d) for d in dates},
        }
        if place_id in semantic:
            entry["semantic_match"] = round(semantic[place_id], 3)
        catalog.append(entry)
    return catalog, by_id, closed


# ============================================================
# 3. Validate the model's plan against the database and real travel times
# ============================================================


def _wait_for_opening(place, start_dt, duration, day_end):
    """Wait until the place opens later the same day, if the visit still fits."""
    day_hours = (place.get("opening_hours") or {}).get(WEEKDAYS_AR[start_dt.weekday()], {})
    openings = sorted(
        datetime.combine(start_dt.date(), parse_hhmm(i["open"]))
        for i in day_hours.get("intervals", [])
        if i.get("open")
    )
    for opening in openings:
        candidate_start = max(start_dt, opening)
        candidate_end = candidate_start + timedelta(minutes=duration)
        if candidate_end > day_end:
            continue
        is_open, note = is_open_for_visit(place, candidate_start, candidate_end)
        if is_open:
            return candidate_start, candidate_end, note
    return None


def validate_and_schedule(
    ai_plan,
    by_id,
    dates,
    arrival_dt,
    departure_dt,
    window,
    lodging_coordinates,
    transport_mode="auto",
    route_cache=None,
    closed_ids=frozenset(),
):
    """Return (plan, scheduled ids, rejections). A rejection records why a stop failed.

    `closed_ids` are database places left out of the candidates because they are
    closed for the whole trip; proposing one is reported as "closed".
    """
    window_start, window_end = window
    allowed_dates = {d.isoformat() for d in dates}

    plan = {d.isoformat(): [] for d in dates}
    scheduled, rejected = set(), {}

    for day in sorted(ai_plan.get("days", []), key=lambda d: d.get("date", "")):
        date_key = day.get("date")
        if date_key not in allowed_dates:
            for stop in day.get("stops", []):
                rejected.setdefault(stop.get("place_id"), {"code": "invalid_date", "date": date_key})
            continue

        day_date = datetime.strptime(date_key, "%Y-%m-%d").date()
        day_start = max(datetime.combine(day_date, window_start), arrival_dt)
        day_end = min(datetime.combine(day_date, window_end), departure_dt)
        current_dt, current_location = day_start, lodging_coordinates

        for stop in day.get("stops", []):
            place_id = stop.get("place_id")
            if place_id in closed_ids:
                rejected[place_id] = {"code": "closed", "date": date_key}
                continue
            if place_id not in by_id:
                rejected[place_id] = {"code": "not_in_database", "date": date_key}
                continue
            if place_id in scheduled:
                continue

            place = by_id[place_id]
            coords = get_coordinates(place)
            routing = get_routing_options(current_location, coords, route_cache=route_cache)
            travel_mode, route = choose_transport_option(routing, transport_mode=transport_mode)
            travel_minutes = math.ceil(route.get("duration_minutes") or 0)
            if current_location is not None and current_location != coords and travel_minutes <= 0:
                travel_minutes = 1

            earliest = current_dt + timedelta(minutes=travel_minutes)
            try:
                proposed = datetime.combine(day_date, parse_hhmm(stop.get("start", "")))
            except (TypeError, ValueError):
                proposed = earliest
            start_dt = max(earliest, proposed)
            duration = get_visit_duration_minutes(place)
            end_dt = start_dt + timedelta(minutes=duration)
            detail = {
                "date": date_key,
                "proposed_start": stop.get("start"),
                "earliest_arrival": earliest.strftime("%H:%M"),
                "visit_minutes": duration,
                "day_window_end": day_end.strftime("%H:%M"),
                "opening_hours": hours_on(place, day_date),
            }

            if end_dt > day_end:
                rejected[place_id] = {"code": "remaining_time", **detail}
                continue

            is_open, opening_note = is_open_for_visit(place, start_dt, end_dt)
            if not is_open:
                waited = _wait_for_opening(place, start_dt, duration, day_end)
                if waited is None:
                    code = "closed" if detail["opening_hours"] == "closed" else "opening_hours"
                    rejected[place_id] = {"code": code, **detail}
                    continue
                start_dt, end_dt, opening_note = waited

            plan[date_key].append(
                {
                    "place_id": place_id,
                    "name_ar": place.get("name_ar"),
                    "name_en": place.get("name_en"),
                    "category": place.get("category"),
                    "start": start_dt.strftime("%H:%M"),
                    "end": end_dt.strftime("%H:%M"),
                    "visit_minutes": duration,
                    "distance_from_previous_km": route.get("distance_km") or 0,
                    "estimated_travel_minutes": int(travel_minutes),
                    "travel_mode": travel_mode,
                    "recommended_mode": routing.get("recommended_mode"),
                    "walking_option": routing.get("walking"),
                    "driving_option": routing.get("driving"),
                    "routing_source": routing.get("source"),
                    "total_time_used_minutes": int(travel_minutes) + duration,
                    "rule_score": None,
                    "reason": stop.get("reason") or "",
                    "opening_hours_note": opening_note,
                    "planned_by": "ai",
                    "ai_proposed_start": stop.get("start"),
                }
            )
            scheduled.add(place_id)
            current_dt, current_location = end_dt, coords

    return plan, scheduled, rejected


# ============================================================
# 4. Repair: turn validator findings into feedback for the model
# ============================================================


def describe_problems(rejected: dict, missing_must_include: list[str]) -> list[dict]:
    problems = []
    for place_id, r in rejected.items():
        code = r["code"]
        if code == "not_in_database":
            text = f"{place_id} is not in `places`. Use only listed place_id values."
        elif code == "invalid_date":
            text = f"{r.get('date')} is not one of trip.dates."
        elif code == "closed":
            text = f"{place_id} is closed on {r['date']}."
        elif code == "opening_hours":
            text = (
                f"{place_id} is open {r['opening_hours']} on {r['date']}; a {r['visit_minutes']}-minute visit "
                f"starting {r['proposed_start']} (earliest arrival {r['earliest_arrival']}) does not fit."
            )
        else:  # remaining_time
            text = (
                f"{place_id} does not fit on {r['date']}: earliest arrival after the previous stop is "
                f"{r['earliest_arrival']} and a {r['visit_minutes']}-minute visit would end after "
                f"{r['day_window_end']}."
            )
        problems.append({"place_id": place_id, "problem": code, "detail": text})
    for place_id in missing_must_include:
        problems.append(
            {
                "place_id": place_id,
                "problem": "must_include_missing",
                "detail": f"{place_id} is in trip.must_include but is neither scheduled nor in `skipped`.",
            }
        )
    return problems


def _quality(scheduled, rejected):
    """Higher is better: more valid stops, fewer rejected ones."""
    return (len(scheduled), -len(rejected))


# ============================================================
# Planner entry point
# ============================================================

REJECTION_MESSAGES = {
    "not_in_database": "المكان غير موجود في قاعدة بيانات رِحال.",
    "invalid_date": "التاريخ خارج أيام الرحلة.",
    "remaining_time": "الوقت المتبقي في اليوم لا يكفي للوصول والزيارة.",
    "opening_hours": "ساعات عمل المكان لا تسمح بزيارة كاملة في الوقت المقترح.",
    "closed": "المكان مغلق في اليوم المقترح.",
    "closed_all_trip": "المكان مغلق طوال أيام الرحلة.",
}


def _unscheduled_entry(place, reason_code=None, reason=None):
    return {
        "place_id": place.get("place_id"),
        "name_ar": place.get("name_ar"),
        "name_en": place.get("name_en"),
        "reason_codes": [reason_code] if reason_code else [],
        "reason": reason or REJECTION_MESSAGES.get(reason_code, "لم يدخل في الخطة."),
        "can_replace": reason_code in {"closed", "closed_all_trip"},
        "status": "closed" if reason_code in {"closed", "closed_all_trip"} else "unscheduled",
    }


def plan_trip(
    places,
    user_preferences,
    preferred_time,
    arrival_dt,
    departure_dt,
    lodging_coordinates=None,
    selected_place_ids=None,
    visited_place_ids=None,
    transport_mode="auto",
    language="ar",
    request_text="",
    mode="ai",
    llm: LLMFunction | None = None,
    embed: EmbedFunction | None = None,
    max_repair_rounds: int = MAX_REPAIR_ROUNDS,
):
    """Build a trip plan. mode="ai" lets the model plan; mode="rules" uses the rule planner."""
    started = clock.perf_counter()
    arrival_dt = to_local_naive(arrival_dt)
    departure_dt = datetime.combine(to_local_naive(departure_dt).date(), time.min)  # checkout day
    preferred_time = normalize_preferred_time(preferred_time)
    meta = {"llm_calls": 0, "repair_rounds": 0, "retrieval": "interest_only"}

    def rules(fallback_reason=None):
        result = recommend_and_plan(
            places=places,
            user_preferences=user_preferences,
            preferred_time=preferred_time,
            arrival_dt=arrival_dt,
            departure_dt=departure_dt,
            lodging_coordinates=lodging_coordinates,
            selected_place_ids=selected_place_ids or None,
            visited_place_ids=visited_place_ids or [],
            weather_by_date={},
            transport_mode=transport_mode,
        )
        result["planner_used"] = "rules"
        if fallback_reason:
            result["ai_fallback_reason"] = fallback_reason
            result["ai_meta"] = {**meta, "latency_ms": round((clock.perf_counter() - started) * 1000)}
        return result

    if mode != "ai":
        return rules()

    dates = trip_dates(arrival_dt, departure_dt)
    window = PLANNING_WINDOWS.get(preferred_time, PLANNING_WINDOWS["any"])

    # --- 1. Retrieve ---------------------------------------------------
    query = " ".join(filter(None, [request_text, *(user_preferences or [])])).strip()
    semantic = {}
    if query:
        try:
            semantic = semantic_scores(places, query, embed)
            meta["retrieval"] = "hybrid"
        except Exception as error:  # embeddings unavailable: rank by interest only
            meta["retrieval_error"] = type(error).__name__

    catalog, by_id, closed = build_candidates(
        places,
        user_preferences,
        lodging_coordinates,
        dates,
        selected_place_ids=selected_place_ids,
        visited_place_ids=visited_place_ids,
        semantic=semantic,
    )
    meta["candidates"] = len(catalog)
    if not catalog:
        return rules("no_candidates")

    payload = {
        "trip": {
            "dates": [d.isoformat() for d in dates],
            "daily_window": {"start": window[0].strftime("%H:%M"), "end": window[1].strftime("%H:%M")},
            "start_datetime": arrival_dt.strftime("%Y-%m-%d %H:%M"),
            "start_location": (
                {"lat": lodging_coordinates[0], "lng": lodging_coordinates[1]} if lodging_coordinates else None
            ),
            "preferred_time": preferred_time,
            "transport_mode": transport_mode,
            "request": request_text,
            "interests": list(user_preferences or []),
            "must_include": list(selected_place_ids or []),
            "language": language,
        },
        "places": catalog,
    }

    # --- 2. Generate ---------------------------------------------------
    llm = llm or openai_llm
    try:
        ai_plan = llm(INSTRUCTIONS, payload, PLAN_SCHEMA)
        meta["llm_calls"] += 1
    except Exception as error:  # model outage, timeout or invalid JSON
        return rules(f"llm_error: {type(error).__name__}")

    route_cache = None
    locations = ([lodging_coordinates] if lodging_coordinates else []) + [get_coordinates(p) for p in by_id.values()]
    try:
        route_cache = build_route_cache(locations)
    except Exception:
        route_cache = None  # straight-line estimates are used instead

    closed_ids = frozenset(p["place_id"] for p in closed)

    def validate(candidate_plan):
        return validate_and_schedule(
            candidate_plan,
            by_id,
            dates,
            arrival_dt,
            departure_dt,
            window,
            lodging_coordinates,
            transport_mode=transport_mode,
            route_cache=route_cache,
            closed_ids=closed_ids,
        )

    # --- 3. Validate, 4. Repair ----------------------------------------
    plan, scheduled, rejected = validate(ai_plan)
    meta["rejected_first_pass"] = len(rejected)
    meta["hallucinated_first_pass"] = sum(1 for r in rejected.values() if r["code"] == "not_in_database")

    for _ in range(max_repair_rounds):
        skipped_ids = {s.get("place_id") for s in ai_plan.get("skipped", [])}
        missing = [
            pid for pid in (selected_place_ids or []) if pid in by_id and pid not in scheduled and pid not in skipped_ids
        ]
        if not rejected and not missing:
            break
        repair_payload = {
            **payload,
            "previous_plan": ai_plan,
            "problems": describe_problems(rejected, missing),
        }
        try:
            repaired = llm(REPAIR_INSTRUCTIONS, repair_payload, PLAN_SCHEMA)
            meta["llm_calls"] += 1
        except Exception:
            break  # keep the plan we already have
        meta["repair_rounds"] += 1
        r_plan, r_scheduled, r_rejected = validate(repaired)
        if _quality(r_scheduled, r_rejected) >= _quality(scheduled, rejected):
            ai_plan, plan, scheduled, rejected = repaired, r_plan, r_scheduled, r_rejected

    if not scheduled:
        return rules("ai_plan_empty_after_validation")

    # --- Unscheduled places, with reasons -----------------------------
    unscheduled, listed = [], set()
    skipped_reasons = {s.get("place_id"): s.get("reason") for s in ai_plan.get("skipped", [])}
    for place_id, r in rejected.items():
        if place_id in by_id and place_id not in scheduled:
            unscheduled.append(_unscheduled_entry(by_id[place_id], r["code"]))
            listed.add(place_id)
    for place_id in selected_place_ids or []:
        if place_id in by_id and place_id not in scheduled and place_id not in listed:
            unscheduled.append(_unscheduled_entry(by_id[place_id], reason=skipped_reasons.get(place_id)))
            listed.add(place_id)
    for place_id, reason in skipped_reasons.items():
        if place_id in by_id and place_id not in scheduled and place_id not in listed:
            unscheduled.append(_unscheduled_entry(by_id[place_id], reason=reason))
            listed.add(place_id)
    for place in closed:
        unscheduled.append(_unscheduled_entry(place, "closed_all_trip"))

    meta.update(
        {
            "model": os.getenv("OPENAI_PLANNER_MODEL", DEFAULT_MODEL) if llm is openai_llm else "custom",
            "stops": len(scheduled),
            "rejected_final": len(rejected),
            "latency_ms": round((clock.perf_counter() - started) * 1000),
        }
    )

    return {
        "plan": plan,
        "planning_dates": list(plan),
        "free_time_gaps": build_free_time_gaps(plan, by_id, window[0], window[1]),
        "scheduled_place_ids": sorted(scheduled),
        "unscheduled_places": unscheduled,
        "planner_used": "ai",
        "ai_summary": ai_plan.get("summary", ""),
        "ai_rejected_stops": [{"place_id": pid, "reason_code": r["code"]} for pid, r in rejected.items()],
        "ai_meta": meta,
        "notes": [
            "الخطة من إعداد الذكاء الاصطناعي، باستخدام أماكن قاعدة بيانات رِحال فقط.",
            "تم التحقق من كل محطة: وجودها في قاعدة البيانات، وساعات العمل، ووقت التنقل الفعلي.",
        ],
    }
