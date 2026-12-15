"""
Rihal API and web app.

    GET  /          the web app (web/index.html)
    GET  /places    the places in the database
    POST /planner   builds a trip plan (AI planner by default, rule-based on request)

Places come from Firestore when Firebase credentials are set
(FIREBASE_CREDENTIALS_JSON or firebase_key.json), otherwise from data/places.xlsx.

Run:  uvicorn main:app --reload   then open http://localhost:8000
"""

import json
import os
from datetime import datetime
from typing import Literal

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from places_data import load_places_from_excel, load_places_from_firestore
from planner.ai_planner import plan_trip

load_dotenv()

HERE = os.path.dirname(os.path.abspath(__file__))

app = FastAPI(title="Rihal API", version="2.0.0")


# ------------------------------------------------------------
# Places source: Firestore if configured, otherwise the workbook
# ------------------------------------------------------------


def connect_firestore():
    credentials_json = os.getenv("FIREBASE_CREDENTIALS_JSON")
    key_path = os.path.join(HERE, "firebase_key.json")
    if not credentials_json and not os.path.exists(key_path):
        return None

    import firebase_admin
    from firebase_admin import credentials, firestore

    if not firebase_admin._apps:
        cred = credentials.Certificate(json.loads(credentials_json) if credentials_json else key_path)
        firebase_admin.initialize_app(cred)
    return firestore.client()


db = connect_firestore()


def load_places() -> list[dict]:
    return load_places_from_firestore(db) if db is not None else load_places_from_excel()


# ------------------------------------------------------------
# Request model
# ------------------------------------------------------------


class UserLocation(BaseModel):
    lat: float
    lng: float


class PlannerRequest(BaseModel):
    start_datetime: datetime
    end_datetime: datetime
    user_location: UserLocation
    interests: list[str] = Field(default_factory=list)
    selected_place_ids: list[str] = Field(default_factory=list)
    preferred_time: Literal["any", "morning", "evening"] = "any"
    transport_mode: Literal["auto", "walking", "driving"] = "auto"

    # Free-text wish, e.g. "a quiet family evening with nature and local food".
    request_text: str = Field(default="", max_length=500)

    language: Literal["ar", "en", "tr", "ur"] = "ar"

    # "ai": the model builds the trip from the places database (default).
    # "rules": the rule-based planner builds it.
    planner_mode: Literal["ai", "rules"] = "ai"


# ------------------------------------------------------------
# Endpoints
# ------------------------------------------------------------


app.mount("/static", StaticFiles(directory=os.path.join(HERE, "web", "static")), name="static")


@app.get("/", include_in_schema=False)
def web_app():
    return FileResponse(os.path.join(HERE, "web", "index.html"))


@app.get("/places")
def get_places():
    places = load_places()
    return {"count": len(places), "places": places}


@app.post("/planner")
def create_plan(request: PlannerRequest):
    if request.end_datetime <= request.start_datetime:
        raise HTTPException(status_code=400, detail="The departure must be after the arrival.")

    places = load_places()
    if not places:
        raise HTTPException(status_code=404, detail="No places found in the database.")

    try:
        result = plan_trip(
            places=places,
            user_preferences=request.interests,
            preferred_time=request.preferred_time,
            arrival_dt=request.start_datetime,
            departure_dt=request.end_datetime,
            lodging_coordinates=(request.user_location.lat, request.user_location.lng),
            selected_place_ids=request.selected_place_ids or None,
            transport_mode=request.transport_mode,
            language=request.language,
            request_text=request.request_text,
            mode=request.planner_mode,
        )
    except Exception as error:
        raise HTTPException(status_code=500, detail=str(error))

    return {
        "success": True,
        "planner_used": result.get("planner_used", "rules"),
        "plan": result.get("plan", {}),
        "planning_dates": result.get("planning_dates", list(result.get("plan", {}))),
        "summary": result.get("ai_summary", ""),
        "scheduled_place_ids": result.get("scheduled_place_ids", []),
        "unscheduled_places": result.get("unscheduled_places", []),
        "ai_meta": result.get("ai_meta"),
        "ai_rejected_stops": result.get("ai_rejected_stops", []),
        "ai_fallback_reason": result.get("ai_fallback_reason"),
    }
