"""
AI trip planner.

The language model builds the itinerary itself, using only the places stored
in Rihal's database (the Firestore `places` collection):

    1. Retrieve   pick the candidate places for this trip from the database
                  (interests, must-visit places, opening hours on the trip dates)
    2. Plan       the model chooses the places, the day and the order, and a
                  reason for each stop, as JSON that follows a fixed schema
    3. Validate   every stop is checked against the database and real travel
                  times: unknown places are dropped, times are shifted to leave
                  room for travel, and visits outside opening hours or the
                  day's window are rejected
    4. Fallback   if the model is unavailable or returns nothing usable, the
                  rule-based planner builds the plan instead

The result has the same shape as `recommend_and_plan()`, so /planner callers
do not change.
"""

from __future__ import annotations

import json
import math
import os
from collections import defaultdict
from datetime import date as date_cls
from datetime import datetime, time, timedelta
from typing import Callable
from zoneinfo import ZoneInfo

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
the places listed in `places`. They come from Rihal's own database.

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
- Match the visitor's interests and preferred time of day.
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


# ============================================================
# 1. Retrieve candidates from the database
# ============================================================


def build_candidates(
    places,
    user_preferences,
    lodging_coordinates,
    dates,
    selected_place_ids=None,
    visited_place_ids=None,
    max_candidates=MAX_CANDIDATES,
):
    """Return (catalog for the model, places by id, places closed for the whole trip)."""
    selected = set(selected_place_ids or [])
    visited = set(visited_place_ids or [])

    ranked, closed = [], []
    for place in places:
        place_id = place.get("place_id")
        coords = get_coordinates(place)
        if not place_id or coords is None or place_id in visited:
            continue
        if selected and place_id not in selected:
            continue

        interest = preference_score(place, user_preferences)
        if not selected and user_preferences and interest <= 0:
            continue
        if closed_all_trip(place, dates):
            closed.append(place)
            continue

        distance = haversine_km(lodging_coordinates, coords) if lodging_coordinates else 0.0
        ranked.append((interest, -distance, place, distance))

    ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
    ranked = ranked[:max_candidates]

    catalog, by_id = [], {}
    for interest, _, place, distance in ranked:
        place_id = place["place_id"]
        lat, lng = get_coordinates(place)
        by_id[place_id] = place
        catalog.append(
            {
                "place_id": place_id,
                "name_ar": place.get("name_ar"),
                "name_en": place.get("name_en"),
                "category": place.get("category"),
                "description": place.get("description"),
                "is_outdoor": bool(place.get("is_outdoor")),
                "visit_minutes": get_visit_duration_minutes(place),
                "interest_match": round(interest, 2),
                "lat": round(lat, 5),
                "lng": round(lng, 5),
                "distance_from_start_km": round(distance, 2),
                "opening_hours": {d.isoformat(): hours_on(place, d) for d in dates},
            }
        )
    return catalog, by_id, closed


# ============================================================
# 3. Validate the model's plan against the database and real travel times
# ============================================================


def _wait_for_opening(place, start_dt, duration, day_end):
    """Latest-possible fix: wait until the place opens later the same day."""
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
):
    window_start, window_end = window
    allowed_dates = {d.isoformat() for d in dates}

    plan = {d.isoformat(): [] for d in dates}
    scheduled, rejected = set(), {}

    for day in sorted(ai_plan.get("days", []), key=lambda d: d.get("date", "")):
        date_key = day.get("date")
        if date_key not in allowed_dates:
            for stop in day.get("stops", []):
                rejected.setdefault(stop.get("place_id"), "invalid_date")
            continue

        day_date = datetime.strptime(date_key, "%Y-%m-%d").date()
        day_start = max(datetime.combine(day_date, window_start), arrival_dt)
        day_end = min(datetime.combine(day_date, window_end), departure_dt)
        current_dt, current_location = day_start, lodging_coordinates

        for stop in day.get("stops", []):
            place_id = stop.get("place_id")
            if place_id not in by_id:
                rejected[place_id] = "not_in_database"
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

            if end_dt > day_end:
                rejected[place_id] = "remaining_time"
                continue

            is_open, opening_note = is_open_for_visit(place, start_dt, end_dt)
            if not is_open:
                waited = _wait_for_opening(place, start_dt, duration, day_end)
                if waited is None:
                    day_hours = (place.get("opening_hours") or {}).get(WEEKDAYS_AR[day_date.weekday()], {})
                    rejected[place_id] = "closed" if not day_hours.get("intervals") else "opening_hours"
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
    mode="ai",
    llm: LLMFunction | None = None,
):
    """Build a trip plan. mode="ai" lets the model plan; mode="rules" uses the rule planner."""
    arrival_dt = to_local_naive(arrival_dt)
    departure_dt = datetime.combine(to_local_naive(departure_dt).date(), time.min)  # checkout day
    preferred_time = normalize_preferred_time(preferred_time)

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
        return result

    if mode != "ai":
        return rules()

    dates = trip_dates(arrival_dt, departure_dt)
    window = PLANNING_WINDOWS.get(preferred_time, PLANNING_WINDOWS["any"])

    catalog, by_id, closed = build_candidates(
        places,
        user_preferences,
        lodging_coordinates,
        dates,
        selected_place_ids=selected_place_ids,
        visited_place_ids=visited_place_ids,
    )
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
            "interests": list(user_preferences or []),
            "must_include": list(selected_place_ids or []),
            "language": language,
        },
        "places": catalog,
    }

    try:
        ai_plan = (llm or openai_llm)(INSTRUCTIONS, payload, PLAN_SCHEMA)
    except Exception as error:  # model outage, timeout or invalid JSON
        return rules(f"llm_error: {type(error).__name__}")

    route_cache = None
    locations = ([lodging_coordinates] if lodging_coordinates else []) + [get_coordinates(p) for p in by_id.values()]
    try:
        route_cache = build_route_cache(locations)
    except Exception:
        route_cache = None  # straight-line estimates are used instead

    plan, scheduled, rejected = validate_and_schedule(
        ai_plan,
        by_id,
        dates,
        arrival_dt,
        departure_dt,
        window,
        lodging_coordinates,
        transport_mode=transport_mode,
        route_cache=route_cache,
    )
    if not scheduled:
        return rules("ai_plan_empty_after_validation")

    unscheduled, listed = [], set()
    skipped_reasons = {s.get("place_id"): s.get("reason") for s in ai_plan.get("skipped", [])}
    for place_id, code in rejected.items():
        if place_id in by_id and place_id not in scheduled:
            unscheduled.append(_unscheduled_entry(by_id[place_id], code))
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

    return {
        "plan": plan,
        "planning_dates": list(plan),
        "free_time_gaps": build_free_time_gaps(plan, by_id, window[0], window[1]),
        "scheduled_place_ids": sorted(scheduled),
        "unscheduled_places": unscheduled,
        "planner_used": "ai",
        "ai_summary": ai_plan.get("summary", ""),
        "ai_rejected_stops": [{"place_id": pid, "reason_code": code} for pid, code in rejected.items()],
        "notes": [
            "الخطة من إعداد الذكاء الاصطناعي، باستخدام أماكن قاعدة بيانات رِحال فقط.",
            "تم التحقق من كل محطة: وجودها في قاعدة البيانات، وساعات العمل، ووقت التنقل الفعلي.",
        ],
    }
