# Rihal (رِحال): AI Trip Planner for Al-Madinah Al-Munawwarah

Rihal is a mobile tourism app for visitors to Madinah. It builds a day-by-day trip with AI from Rihal's own database of curated places, fills free time with nearby spots, and finds walking routes that favor shade.

The app is built with Flutter and runs in Arabic, English, Turkish and Urdu. The backend is FastAPI with Firebase Firestore.

## Features

- **AI trip planner:** the model chooses the places, the day and the order for the visitor's dates, interests and starting point, using only places from Rihal's database. Every stop is then checked against real opening hours and travel times.
- **Discover Now:** suggests cafes, markets and sights the visitor can reach and enjoy in a free gap before the next activity.
- **Shade route:** finds a walking route that favors shade, from building shadows and the sun's position at the departure time.
- **Curated places database:** 23 places in Madinah (mosques, museums, heritage districts, farms, cafes and restaurants), each with categories, interest scores, visit time, description and opening hours for every day of the week.

## How the AI planner works

```mermaid
flowchart LR
    A[Trip request<br/>dates, interests,<br/>start point, must-visit places] --> B[1. Retrieve<br/>matching places<br/>from Firestore]
    B --> C[2. Plan<br/>LLM picks places,<br/>days and order as JSON]
    C --> D[3. Validate<br/>database, opening hours,<br/>real travel times]
    D --> E[Trip plan]
    C -. model unavailable<br/>or empty plan .-> F[Rule-based planner]
    F --> E
```

1. **Retrieve:** the places that match the visitor's interests (or the places they picked) are read from Firestore, with their opening hours on each trip date. Places closed for the whole trip are left out.
2. **Plan:** the model receives the trip details and the candidate places and returns the itinerary as JSON that follows a strict schema: the place for each stop, its start time and a short reason, plus a summary.
3. **Validate:** each stop is checked before it reaches the app. Places that are not in the database are dropped. Start times are moved later when there is not enough time to travel from the previous stop (openrouteservice travel times). Visits outside opening hours or the day's window are rejected, unless waiting for the place to open still fits the day.
4. **Fallback:** if the model is unavailable or returns nothing usable, the rule-based planner builds the trip, so the visitor always gets a plan.

The response keeps the same format for both planners and says which one built the trip (`planner_used`).

## Tech stack

| Part | Tools |
| --- | --- |
| Mobile app | Flutter, flutter_map, geolocator, 4-language localization |
| Backend | Python, FastAPI, Firebase Firestore |
| AI | OpenAI Responses API with structured output (JSON schema) |
| Routing | openrouteservice (walking and driving times), NetworkX on the OpenStreetMap walking network |
| Places search | Geoapify Places |
| Shade route | OpenStreetMap buildings, Shapely, Astral (sun position) |

## API

| Method | Endpoint | Description |
| --- | --- | --- |
| `GET` | `/places` | All places in the database |
| `POST` | `/planner` | Builds a trip. `planner_mode` is `ai` (default) or `rules`; `language` is `ar`, `en`, `tr` or `ur` |
| `POST` | `/discover-now` | Nearby places that fit a free time gap |
| `POST` | `/shade-route` | Shaded walking route between two points |

## Project structure

```
rihal/
├── lib/                          Flutter app (screens, localization, API client)
├── assets/images/                place photos
├── backend/
│   ├── main.py                   FastAPI app and endpoints
│   ├── llm/
│   │   ├── ai_planner.py         AI trip planner: retrieve, plan, validate, fallback
│   │   ├── plan_explainer.py     turns the plan into a readable itinerary
│   │   └── discover_explainer.py
│   ├── rahhal_rules_dynamic.py   rule-based planner (also the fallback)
│   ├── services/                 routing, Discover Now, shade route
│   ├── data/                     OpenStreetMap walking network of Madinah
│   ├── rihal_places_FINAL_v1.xlsx  places database (source for Firestore)
│   ├── places_excel.py           reads the workbook into Firestore records
│   ├── import_places.py          uploads the places to Firestore
│   └── tests/                    AI planner tests (offline, no keys needed)
└── android/ ios/ web/ ...        Flutter platform folders
```

## Running the backend

```bash
cd backend
pip install -r requirements.txt
uvicorn main:app --reload
```

Environment variables (in `backend/.env`):

| Variable | Used for |
| --- | --- |
| `OPENAI_API_KEY` | AI planner and explanations |
| `OPENAI_PLANNER_MODEL` | optional, the model the planner uses |
| `OPENROUTESERVICE_API_KEY` | walking and driving travel times |
| `GEOAPIFY_API_KEY` | Discover Now |
| `FIREBASE_CREDENTIALS_JSON` | Firebase service account (or put `firebase_key.json` in `backend/`) |

To load the places into Firestore: `python import_places.py`.

## Tests

```bash
cd backend
pip install -r requirements-dev.txt
pytest
```

The tests run the AI planner on the real places database with a stand-in model, so they need no API keys. They check that the model's plan is kept when it is valid, that places not in the database are dropped, that closed places and impossible times are rejected or moved, and that the rule-based planner takes over when the model fails.

## Running the app

```bash
flutter pub get
flutter run --dart-define=API_BASE_URL=http://10.0.2.2:8000
```

`API_BASE_URL` points the app at the backend (`10.0.2.2` is your computer as seen from the Android emulator). In the app, Trip Setup collects the dates, accommodation, preferred time and interests, Explore adds must-visit places, and **My Plan** sends them to `/planner` and shows the AI-built days.

## Team

Team project, forked from [iqplk/rihal](https://github.com/iqplk/rihal). This fork adds the AI trip planner (`backend/llm/ai_planner.py`) and its tests.
