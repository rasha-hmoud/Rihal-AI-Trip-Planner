"""
Rihal API.

    GET  /places    the places in the database
    POST /planner   builds a trip plan (AI planner by default, rule-based on request)

Run:  uvicorn main:app --reload
"""

import json
import os
from datetime import datetime
from typing import Literal

import firebase_admin
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from firebase_admin import credentials, firestore
from pydantic import BaseModel, Field

from places_data import load_places_from_firestore
from planner.ai_planner import plan_trip

load_dotenv()

app = FastAPI(title="Rihal API", version="2.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://rihal-fc413.web.app",
        "https://rihal-fc413.firebaseapp.com",
        "http://localhost:3000",
        "http://localhost:8080",
        "http://127.0.0.1:3000",
        "http://127.0.0.1:8080",
    ],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ------------------------------------------------------------
# Firebase: FIREBASE_CREDENTIALS_JSON, or firebase_key.json next to this file
# ------------------------------------------------------------

if not firebase_admin._apps:
    credentials_json = os.getenv("FIREBASE_CREDENTIALS_JSON")
    if credentials_json:
        cred = credentials.Certificate(json.loads(credentials_json))
    else:
        cred = credentials.Certificate(os.path.join(os.path.dirname(os.path.abspath(__file__)), "firebase_key.json"))
    firebase_admin.initialize_app(cred)

db = firestore.client()


# ------------------------------------------------------------
# Request models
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
    preferred_time: str = "any"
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


@app.get("/")
def home():
    return {"message": "Welcome to Rihal API!"}


@app.get("/places")
def get_places():
    places = load_places_from_firestore(db)
    return {"count": len(places), "places": places}


@app.post("/planner")
def create_plan(request: PlannerRequest):
    if request.end_datetime <= request.start_datetime:
        raise HTTPException(status_code=400, detail="end_datetime must be after start_datetime")

    places = load_places_from_firestore(db)
    if not places:
        raise HTTPException(status_code=404, detail="No places found in the database")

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
        "explanation": result.get("ai_summary", ""),
        "scheduled_place_ids": result.get("scheduled_place_ids", []),
        "unscheduled_places": result.get("unscheduled_places", []),
        "free_time_gaps": result.get("free_time_gaps", {}),
        "ai_meta": result.get("ai_meta"),
        "ai_fallback_reason": result.get("ai_fallback_reason"),
        "notes": result.get("notes", []),
    }
