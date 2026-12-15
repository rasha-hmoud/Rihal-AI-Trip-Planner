![Rihal](docs/images/rihal_banner.jpg)

# Rihal (رِحال): AI Trip Planner for Al-Madinah Al-Munawwarah

An AI travel companion for visitors to Madinah. An LLM builds each visitor's day-by-day trip from a curated database of local places, retrieved with hybrid semantic search, and every stop it proposes is checked against real opening hours and travel times.

## The concept

**The problem.** A visitor with a few days in Madinah has to work out which places match their interests, which are open when, how long each visit takes, and how to order them around where they are staying without crossing the city back and forth. General chatbots answer from memory and leave the checking to the visitor; map apps show places but do not build a plan.

**The idea.** Let an LLM do the planning, but only with data that can be trusted:

- **Personal:** the plan follows the visitor's interests, the places they want to see, and a free-text wish in their own words.
- **Grounded:** the model can only choose from a curated database of local places, each with descriptions, visit times and opening hours for every weekday.
- **Verified:** every stop is checked against opening hours, real travel times and the day's schedule before the visitor sees it, and problems are sent back to the model to fix.
- **Always available:** if the model is down, a rule-based planner produces the plan instead.

Two features extend the idea during the trip: **Discover Now** fills a free gap with places the visitor can reach in time, and the **shade route** finds walking paths that favor shade in Madinah's heat.

## AI architecture

```mermaid
flowchart TD
    R["Trip request<br/>dates · start point · interests<br/>must-visit places · free-text wish"] --> S

    subgraph RAG["1 · Retrieve"]
        S["Hybrid search over the places DB<br/>embeddings + cosine similarity<br/>blended with interest scores"] --> C["Candidates with opening hours<br/>for each trip date"]
    end

    C --> G["2 · Generate<br/>LLM plans days, order and reasons<br/>JSON schema, strict mode"]
    G --> V["3 · Validate<br/>place exists · open for the whole visit<br/>real travel time · fits the day"]
    V -->|problems found| P["4 · Repair<br/>validator findings sent back<br/>model returns a corrected plan"]
    P --> V
    V -->|valid stops| O["Trip plan"]
    G -. model unavailable .-> F["Rule-based planner"]
    V -. nothing valid .-> F
    F --> O
```

### 1. Retrieval-augmented generation over the places database

The model never plans from its own knowledge. It only sees the places retrieved for this trip from Rihal's database (Firestore): 23 curated places with category, description, visit time, interest scores and opening hours for every weekday.

- **Semantic search:** each place's name, category and description is embedded (`text-embedding-3-small`). The visitor's free-text wish and interest chips are embedded the same way, and places are scored by cosine similarity.
- **Hybrid ranking:** the semantic score is min-max normalized and blended 50/50 with the rule-based interest score. A request such as "mosques, then a quiet cafe" brings cafes into the candidates even though no interest chip covers them.
- **Vector cache:** embeddings are stored with a hash of the place text, so a place is only re-embedded when its data changes.
- **Context building:** each candidate goes to the model with its relevance, coordinates, distance from the start point and opening hours on each trip date. Places closed for the whole trip are filtered out before the model sees them.

### 2. Structured generation

The model returns the itinerary through the OpenAI Responses API with a JSON schema in strict mode: for each day, the stops in order with `place_id`, start time and a one-line reason, plus the places it skipped and a short summary in the visitor's language. Hard rules (database places only, opening hours, travel time, daily window, must-visit places) and planning guidance (group nearby places, avoid outdoor sites at midday, meals at meal times) are in the system instructions.

### 3. Grounding and validation

A deterministic validator checks every stop before it reaches the app:

- places that are not in the database are dropped (hallucination guard)
- travel time from the previous stop comes from the openrouteservice matrix (straight-line estimate if the service is down), and start times are moved later when the model left too little time
- visits must fall inside opening hours and the day's window; if the place opens later the same day, the visit waits for it

### 4. Self-correction loop

When the validator rejects stops or a must-visit place is missing, its findings go back to the model as specific problems, together with the previous plan: for example, that a museum is closed on the chosen date, or that a 90-minute visit after the earliest possible arrival would end after the day's window. The model returns a corrected plan, which is validated again, and the better of the two plans is kept.

### 5. Graceful degradation

If the embeddings API fails, retrieval ranks by interest scores only. If the model fails or nothing valid survives validation, the rule-based planner builds the trip. The response says which planner was used (`planner_used`), so the app always gets a plan in the same format.

### 6. Observability

Every AI plan returns `ai_meta`: retrieval mode, number of candidates, model calls, repair rounds, stops rejected on the first pass and at the end, hallucinated places and latency.

### 7. Evaluation

`backend/evals/` runs the planner on 7 fixed scenarios (religious sites over two days, history with must-visit places, a family nature evening, Friday closures, a free-text cafe request, shopping on foot, a late arrival with many must-visit places) and reports, per scenario:

| Metric | What it measures |
| --- | --- |
| `stops` | visits in the final plan |
| `must_include` | share of must-visit places that made it into the plan |
| `interest_match` | share of stops that match the visitor's interests |
| `outdoor_midday` | outdoor visits between 11:00 and 16:00 |
| `avg_travel_min`, `idle_min_per_day` | travel per leg and waiting time between stops |
| `rejected_first`, `hallucinated` | stops the validator rejected in the model's first plan, and places not in the database |
| `repairs`, `llm_calls`, `fallback` | repair rounds, model calls, and whether the rule-based planner took over |

```bash
cd backend
python evals/run_eval.py --planner both   # AI planner next to the rule-based baseline
```

## During the trip

- **Discover Now:** cafes, markets and sights the visitor can reach and enjoy in a free gap before the next activity (Geoapify Places + travel times).
- **Shade route:** a walking route that favors shade, computed from OpenStreetMap building footprints and the sun's position at the departure time.

## Tech stack

| Part | Tools |
| --- | --- |
| LLM | OpenAI Responses API, JSON schema structured output |
| Retrieval | OpenAI embeddings, NumPy cosine similarity, hybrid ranking |
| Backend | Python, FastAPI, Pydantic, Firebase Firestore |
| Routing | openrouteservice matrix, NetworkX on the OpenStreetMap walking network |
| Geo | Geoapify Places, Shapely, pyproj, Astral (sun position) |
| Client | Flutter (Arabic, English, Turkish, Urdu) |
| Testing | pytest with a stand-in model and embedder (no API keys needed) |

## API

| Method | Endpoint | Description |
| --- | --- | --- |
| `POST` | `/planner` | Builds a trip. `planner_mode`: `ai` (default) or `rules`. `request_text`: optional free-text wish. `language`: `ar`, `en`, `tr` or `ur` |
| `GET` | `/places` | All places in the database |
| `POST` | `/discover-now` | Nearby places that fit a free time gap |
| `POST` | `/shade-route` | Shaded walking route between two points |

Example `/planner` request:

```json
{
  "start_datetime": "2027-01-10T09:00:00",
  "end_datetime": "2027-01-12T09:00:00",
  "user_location": {"lat": 24.4672, "lng": 39.6111},
  "interests": ["أماكن دينية"],
  "selected_place_ids": ["P02"],
  "request_text": "أبغى أزور المساجد التاريخية وبعدها أجلس في مقهى هادئ",
  "preferred_time": "any",
  "transport_mode": "auto",
  "language": "ar"
}
```

The response holds the plan by date (place, start, end, travel mode and minutes, reason), places that did not fit with the reason, the model's summary, `planner_used` and `ai_meta`.

## Project structure

```
backend/
├── main.py                     FastAPI app and endpoints
├── llm/
│   ├── ai_planner.py           retrieve → generate → validate → repair → fallback
│   ├── place_retrieval.py      embeddings, vector cache, cosine search
│   ├── plan_explainer.py       turns a plan into a readable itinerary
│   └── discover_explainer.py
├── rahhal_rules_dynamic.py     rule-based planner (baseline and fallback)
├── services/                   routing, Discover Now, shade route
├── evals/                      evaluation scenarios and metrics
├── tests/                      21 offline tests
├── data/                       OpenStreetMap walking network of Madinah
├── rihal_places_FINAL_v1.xlsx  places database (source for Firestore)
├── places_excel.py             reads the workbook into Firestore records
└── import_places.py            uploads the places to Firestore
lib/                            Flutter client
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
| `OPENAI_API_KEY` | trip planning, embeddings and explanations |
| `OPENAI_PLANNER_MODEL` | optional, the model the planner uses |
| `OPENAI_EMBEDDING_MODEL` | optional, defaults to `text-embedding-3-small` |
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

The 21 tests run on the real places data with a stand-in model and embedder, so they need no API keys. They cover hybrid retrieval and the vector cache, hallucinated places, closed places and impossible times, the repair loop (including discarding a worse repair), must-visit places, the fallbacks, and the evaluation harness.
