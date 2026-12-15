"""
Rihal's places database.

The places are curated in data/places.xlsx and uploaded to the Firestore
`places` collection (import_places.py). The API reads them from Firestore;
the tests and evaluations read the same records from the workbook.
"""

from __future__ import annotations

import os
from datetime import datetime, time

import pandas as pd

DEFAULT_EXCEL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "places.xlsx")


def clean_value(value):
    """Convert pandas/numpy values into plain Python values Firestore can store."""
    if pd.isna(value):
        return None
    if hasattr(value, "item"):
        try:
            value = value.item()
        except (ValueError, AttributeError):
            pass
    return value


def format_time(value):
    """Convert an Excel time cell into an HH:MM string."""
    if pd.isna(value):
        return None
    if isinstance(value, (time, datetime)):
        return value.strftime("%H:%M")
    text = str(value)
    try:
        return pd.to_datetime(text).strftime("%H:%M")
    except (ValueError, TypeError):
        return text


def _opening_hours(hours_df: pd.DataFrame, place_id: str) -> dict:
    opening_hours = {}
    for _, row in hours_df[hours_df["place_id"] == place_id].iterrows():
        day = clean_value(row["day"])
        if day is None:
            continue
        open_time = format_time(row["open_time"])
        close_time = format_time(row["close_time"])
        note = clean_value(row["notes"])
        entry = opening_hours.setdefault(day, {"intervals": [], "notes": []})
        # Both times empty means the place is closed that day.
        if open_time is not None and close_time is not None:
            entry["intervals"].append({"open": open_time, "close": close_time})
        if note:
            entry["notes"].append(note)
    return opening_hours


def load_places_from_excel(path: str = DEFAULT_EXCEL_PATH) -> list[dict]:
    """Return one Firestore-shaped record per place (P01, P02, ...)."""
    places_df = pd.read_excel(path, sheet_name="الأماكن")
    hours_df = pd.read_excel(path, sheet_name="ساعات_الفتح")

    places = []
    for _, row in places_df.iterrows():
        place_id = clean_value(row["place_id"])
        if place_id is None:
            continue
        place_id = str(place_id).strip()
        if not place_id.startswith("P"):
            continue  # header / explanation rows

        is_outdoor = clean_value(row["is_outdoor"])
        data = {
            "place_id": place_id,
            "name_ar": clean_value(row["name_ar"]),
            "name_en": clean_value(row["name_en"]),
            "location": {"lat": clean_value(row["lat"]), "lng": clean_value(row["lng"])},
            "category": clean_value(row["category"]),
            "is_outdoor": bool(is_outdoor) if is_outdoor is not None else None,
            "avg_visit_min": clean_value(row["avg_visit_min"]),
            "price_sar": clean_value(row["price_sar"]),
            "interests": {
                "history": clean_value(row["history"]),
                "culture": clean_value(row["culture"]),
                "nature": clean_value(row["nature"]),
                "shopping": clean_value(row["shopping"]),
                "food": clean_value(row["food"]),
            },
            "description": clean_value(row["description"]),
            "notes": clean_value(row["notes"]),
            "opening_hours": _opening_hours(hours_df, place_id),
        }
        places.append({key: value for key, value in data.items() if value is not None})
    return places


def load_places_from_firestore(db) -> list[dict]:
    """All documents of the Firestore `places` collection."""
    places = []
    for doc in db.collection("places").stream():
        data = doc.to_dict()
        data.setdefault("place_id", doc.id)
        places.append(data)
    return places
