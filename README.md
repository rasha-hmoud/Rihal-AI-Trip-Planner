![Rihal](docs/images/rihal_banner.jpg)

# Rihal (رِحال): AI Trip Planner for Madinah

An LLM plans a visitor's trip in Madinah using only places from a curated database, then every stop is checked against opening hours and real travel times. A web app in Arabic and English, styled after Rihal's original mobile app, shows the plan day by day with place photos, a map of the route, the reason for each stop, and how the AI built it.

## The idea

A visitor with a few days in Madinah has to work out which places match their interests, when each one is open, and how to order them around where they are staying. A chatbot answers from memory and can invent places or wrong hours. Rihal lets the LLM do the planning, but grounds it in real data and verifies its answer.

## How it works

```mermaid
flowchart LR
    A[Trip request] --> B[1. Retrieve<br/>hybrid search<br/>over places DB]
    B --> C[2. Generate<br/>LLM builds the plan<br/>as JSON]
    C --> D[3. Validate<br/>DB, opening hours,<br/>travel time]
    D -->|valid| E[Trip plan]
    D -->|problems| F[4. Repair<br/>LLM fixes its plan]
    F --> D
    C -. LLM down .-> G[Rule-based<br/>fallback]
    G --> E
```

1. **Retrieve:** find the places that fit this visitor. Each place description is embedded once; the visitor's interests and free-text wish are embedded and compared by cosine similarity, then blended with an interest score (hybrid search).
2. **Generate:** the LLM gets the trip details and the retrieved places, and returns the plan (days, order, start times, a reason per stop) as JSON that must follow a strict schema.
3. **Validate:** code checks every stop. Places not in the database are dropped, closed places are rejected, and start times move later if there is not enough travel time.
4. **Repair:** the problems found are sent back to the LLM to fix, and the better plan is kept. If the LLM is down or nothing valid is left, a rule-based planner builds the trip instead.

## AI engineering in this project

| Technique | Where |
| --- | --- |
| RAG with hybrid search (embeddings + cosine similarity + interest scores) | `planner/retrieval.py`, `build_candidates()` |
| Embedding cache, re-embeds a place only when its text changes | `planner/retrieval.py` |
| Structured output with a strict JSON schema | `PLAN_SCHEMA` in `planner/ai_planner.py` |
| Grounding: the model can only use places from the database | `validate_and_schedule()` |
| Self-correction: validator feedback goes back to the model | `describe_problems()` and the repair loop in `plan_trip()` |
| Fallback when the LLM or embeddings fail | `plan_trip()` |
| Evaluation: AI planner vs rule-based baseline on 7 scenarios | `evals/run_eval.py` |
| Offline tests with a stand-in LLM and embedder | `tests/` (26 tests) |

## Example request

```json
POST /planner
{
  "start_datetime": "2027-01-10T09:00:00",
  "end_datetime": "2027-01-12T09:00:00",
  "user_location": {"lat": 24.4672, "lng": 39.6111},
  "interests": ["أماكن دينية"],
  "request_text": "أبغى أزور المساجد التاريخية وبعدها أجلس في مقهى هادئ"
}
```

The response has the plan by date (place, start, end, travel time, reason), the places that did not fit with the reason, a short summary, which planner was used, and run details: model calls, repairs, rejected stops and latency.

## Project structure

```
backend/
├── main.py                 API and web app: GET /, GET /places, POST /planner
├── planner/
│   ├── ai_planner.py       retrieve → generate → validate → repair
│   ├── retrieval.py        embeddings and semantic search
│   ├── rules_planner.py    rule-based planner (baseline and fallback)
│   └── routing.py          travel times (openrouteservice)
├── web/index.html          the web app (Arabic and English)
├── web/static/             logo and place photos
├── places_data.py          places from the workbook or Firestore
├── data/places.xlsx        23 curated places with opening hours
├── evals/                  evaluation scenarios and metrics
└── tests/
```

## Run it

```bash
cd backend
pip install -r requirements.txt
echo "OPENAI_API_KEY=sk-..." > .env
uvicorn main:app --reload
```

Open http://localhost:8000, fill in the trip and press **Plan my trip**. The plan shows on the map and as a day-by-day list, with a strip that shows each step of the AI pipeline for that plan (places retrieved, model calls, stops rejected, repairs). Switch the planner to **Rules** to compare with the rule-based baseline.

Optional settings in `backend/.env`:

| Variable | Used for |
| --- | --- |
| `OPENROUTESERVICE_API_KEY` | real travel times (straight-line estimates without it) |
| `OPENAI_PLANNER_MODEL`, `OPENAI_EMBEDDING_MODEL` | other models than the defaults |
| `FIREBASE_CREDENTIALS_JSON` | read places from Firestore instead of `data/places.xlsx` (upload them with `python import_places.py`) |

**Evaluate:** `python evals/run_eval.py --planner both` compares the AI planner with the rule-based baseline on stops planned, must-visit coverage, interest match, travel and idle time, rejected and hallucinated stops, and repairs.

**Test:** `pip install -r requirements-dev.txt && pytest` (no API keys needed).
