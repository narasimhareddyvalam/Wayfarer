# Wayfarer — AI Trip Planner

A Flask web app that plans trips with an LLM. Users sign up, plan trips from a
destination, number of days, budget, travel month, mood, group, pace, type of stay
and activity preferences, and every plan is saved to **My trips**.

Features
- Accounts: sign up, log in, log out (passwords hashed, signed session cookie)
- Hour-by-hour plan for every day (e.g. 08:00–09:00 breakfast at a named café), inside the user's
  "start my day at / end my day at" hours, with a cost and a map link on every time slot
- Edit times: change any time or activity, add or delete slots; moving a time pushes the later slots
- "It's raining" switch that shows the rainy-day Plan B for every day
- Real weather: with a start date in the next 16 days, each day shows the real forecast from
  Open-Meteo (free, no key) and the AI plans around it; otherwise it uses the usual weather for the month
- Budget breakdown bar with the user's limit; totals are recalculated on the server
- Change any single day with a short instruction (e.g. "more relaxed"); the budget on top updates too
- My trips: open, rename and delete saved itineraries; each user only sees their own
- Copy plan, print view, works on phones

## Run

```bash
cd Wayfarer
python3.12 -m venv .venv          # or: uv venv -p 3.12 .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env              # put your free Groq key and a random SECRET_KEY in .env
.venv/bin/python app.py
```

Open http://localhost:5001 and create an account. Data is stored in `wayfarer.db`
(SQLite), created automatically on first run.

## Pages and API

| Method | Path | What it does |
|---|---|---|
| GET/POST | `/signup`, `/login` | create account / log in |
| POST | `/logout` | log out |
| GET | `/` | planner |
| GET | `/trips` | list of the user's saved trips |
| GET | `/trips/<id>` | open a saved trip |
| POST | `/trips/<id>/rename`, `/trips/<id>/delete` | manage a saved trip |
| POST | `/api/plan` | JSON: plan a trip and save it |
| POST | `/api/regenerate-day` | JSON: `{trip_id, day, tweak}` rewrite one day and save it |
| POST | `/api/update-schedule` | JSON: `{trip_id, day, schedule}` save the user's edited time slots |

The LLM is called through the OpenAI-compatible API, so switching from Groq to
Gemini only needs `LLM_BASE_URL` and `LLM_MODEL` changed in `.env`.
