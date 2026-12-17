"""Wayfarer - an AI trip planner with user accounts.

Pages
  GET  /                 planner (login required)
  GET  /trips            the user's saved trips
  GET  /trips/<id>       open a saved trip in the planner
  GET/POST /login, /signup, POST /logout

REST API (JSON, login required)
  POST /api/plan                  build a trip plan and save it
  POST /api/regenerate-day        rewrite one day of a saved trip
  POST /api/update-schedule       save the user's own edits to one day's time slots
  POST /trips/<id>/rename         rename a saved trip (form)
  POST /trips/<id>/delete         delete a saved trip (form)

The LLM is called through the OpenAI-compatible API, so it works with
Groq (default, free tier) or Gemini by changing LLM_BASE_URL / LLM_MODEL in .env.
Users and trips are stored in a local SQLite file (wayfarer.db).
If the trip starts within the next 16 days, the real forecast comes from
Open-Meteo (free, no API key); otherwise the AI uses the usual weather for the month.
"""

import json
import os
import re
import secrets
import sqlite3
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from functools import wraps

from dotenv import load_dotenv
from flask import (Flask, abort, g, jsonify, redirect, render_template, request,
                   session, url_for)
from openai import OpenAI
from werkzeug.security import check_password_hash, generate_password_hash

load_dotenv()

LLM_API_KEY = os.getenv("LLM_API_KEY", "").strip()
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://api.groq.com/openai/v1")
LLM_MODEL = os.getenv("LLM_MODEL", "openai/gpt-oss-120b")
# gpt-oss models "think" before answering; low effort is much faster and still plans well
LLM_EXTRA = {"extra_body": {"reasoning_effort": os.getenv("LLM_REASONING_EFFORT", "low")}} if "gpt-oss" in LLM_MODEL else {}

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.getenv("WAYFARER_DB") or os.path.join(BASE_DIR, "wayfarer.db")

MOODS = {"relax", "adventure", "romantic", "party", "culture"}
TRAVELLERS = {"solo", "couple", "friends", "family"}
PACES = {"chill", "balanced", "packed"}
STAYS = {"hostel", "budget hotel", "mid-range hotel", "boutique hotel", "luxury hotel"}
MAX_DAYS = 14
MAX_GROUP = 12
FORECAST_DAYS = 16  # Open-Meteo gives a daily forecast up to 16 days ahead
SLOT_TYPES = {"food", "sight", "activity", "travel", "rest", "nightlife"}
MAX_SLOTS = 16
TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
MONTHS = ["January", "February", "March", "April", "May", "June", "July",
          "August", "September", "October", "November", "December"]

app = Flask(__name__)
app.config.update(
    SECRET_KEY=os.getenv("SECRET_KEY") or secrets.token_hex(32),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",  # blocks cross-site form posts using the session
)


class PlannerError(Exception):
    """An error with a message that is safe to show to the user."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.message = message
        self.status = status


@app.errorhandler(PlannerError)
def handle_planner_error(err):
    return jsonify({"error": err.message}), err.status


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT NOT NULL,
    email         TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    created_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS trips (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title       TEXT NOT NULL,
    plan_json   TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_trips_user ON trips(user_id);
"""


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    with sqlite3.connect(DB_PATH) as db:
        db.executescript(SCHEMA)


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def current_user():
    user_id = session.get("user_id")
    if user_id is None:
        return None
    if "user" not in g:
        g.user = get_db().execute("SELECT id, name, email FROM users WHERE id = ?", (user_id,)).fetchone()
    return g.user


def login_required(view):
    """Redirect pages to /login; return 401 JSON for API calls."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if current_user() is None:
            session.clear()
            if request.path.startswith("/api/"):
                return jsonify({"error": "Your session ended. Please log in again."}), 401
            return redirect(url_for("login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


def get_trip_row(trip_id):
    """Load a trip that belongs to the logged-in user, or 404."""
    row = get_db().execute(
        "SELECT * FROM trips WHERE id = ? AND user_id = ?", (trip_id, current_user()["id"])
    ).fetchone()
    if row is None:
        abort(404)
    return row


@app.context_processor
def inject_user():
    return {"user": current_user()}


# ---------------------------------------------------------------------------
# LLM helper
# ---------------------------------------------------------------------------

def ask_llm(system_prompt, user_prompt):
    """Send a prompt to the LLM and return its reply parsed as JSON."""
    if not LLM_API_KEY or LLM_API_KEY == "paste-your-key-here":
        raise PlannerError("No API key found. Add your key to the .env file and restart the app.", 500)

    client = OpenAI(api_key=LLM_API_KEY, base_url=LLM_BASE_URL)
    for attempt in range(3):
        try:
            response = client.chat.completions.create(
                model=LLM_MODEL,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                response_format={"type": "json_object"},
                temperature=0.7,
                # hour-by-hour plans are long: give the model room to finish the answer
                max_completion_tokens=16000,
                **LLM_EXTRA,
            )
            break
        except Exception as exc:  # network errors, bad key, rate limits...
            # Long answers sometimes come back as broken JSON; asking again usually works
            if "validate JSON" in str(exc) and attempt < 2:
                continue
            raise PlannerError(f"The AI service failed: {exc}", 502)

    text = (response.choices[0].message.content or "").strip()
    # Some models wrap JSON in ``` fences even in JSON mode.
    if text.startswith("```"):
        text = text.strip("`").removeprefix("json").strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        raise PlannerError("The AI returned an unreadable answer. Please try again.", 502)


# ---------------------------------------------------------------------------
# Trip input
# ---------------------------------------------------------------------------

def pick(value, allowed, default):
    value = str(value or "").strip().lower()
    return value if value in allowed else default


def read_trip(data):
    """Validate the trip form and return a clean dict."""
    destination = str(data.get("destination", "")).strip()
    if not destination:
        raise PlannerError("Please enter a destination.")

    try:
        days = int(data.get("days", 0))
    except (TypeError, ValueError):
        raise PlannerError("Number of days must be a whole number.")
    if not 1 <= days <= MAX_DAYS:
        raise PlannerError(f"Number of days must be between 1 and {MAX_DAYS}.")

    try:
        budget = float(data.get("budget", 0))
    except (TypeError, ValueError):
        raise PlannerError("Budget must be a number.")
    if budget <= 0:
        raise PlannerError("Budget must be more than 0.")

    travellers = pick(data.get("travellers"), TRAVELLERS, "solo")
    try:
        group_size = int(data.get("group_size") or 1)
    except (TypeError, ValueError):
        group_size = 1
    group_size = 1 if travellers == "solo" else max(2, min(group_size, MAX_GROUP))

    activities = [str(a).strip()[:40] for a in data.get("activities", []) if str(a).strip()]

    month = str(data.get("month", "")).strip()[:20]
    start_date = ""
    raw_date = str(data.get("start_date") or "").strip()
    if raw_date:
        try:
            start = date.fromisoformat(raw_date)
        except ValueError:
            raise PlannerError("Start date is not a valid date.")
        if start < date.today():
            raise PlannerError("Start date can't be in the past.")
        start_date = start.isoformat()
        month = MONTHS[start.month - 1]  # the date decides the month

    day_start = str(data.get("day_start") or "08:00").strip()
    day_end = str(data.get("day_end") or "22:00").strip()
    if not TIME_RE.match(day_start) or not TIME_RE.match(day_end):
        raise PlannerError("Day hours must be times like 08:00 and 22:00.")
    if to_minutes(day_end) - to_minutes(day_start) < 4 * 60:
        raise PlannerError("Leave at least 4 hours between the start and the end of your day.")

    return {
        "destination": destination[:100],
        "days": days,
        "budget": budget,
        "currency": str(data.get("currency", "USD")).strip()[:3].upper() or "USD",
        "month": month,
        "start_date": start_date,
        "day_start": day_start,
        "day_end": day_end,
        "mood": pick(data.get("mood"), MOODS, "relax"),
        "travellers": travellers,
        "group_size": group_size,
        "pace": pick(data.get("pace"), PACES, "balanced"),
        "stay": pick(data.get("stay"), STAYS, "mid-range hotel"),
        "hidden_gems": bool(data.get("hidden_gems")),
        "activities": activities[:10],
        "notes": str(data.get("notes", "")).strip()[:500],
    }


PACE_TEXT = {
    "chill": "2 main things a day with long breaks",
    "balanced": "3 main things a day",
    "packed": "4 or more things a day, early starts",
}


def describe_trip(trip):
    """Turn the trip dict into plain text for the prompt."""
    who = "1 solo traveller" if trip["travellers"] == "solo" else f"{trip['group_size']} people ({trip['travellers']})"
    lines = [
        f"Destination: {trip['destination']}",
        f"Number of days: {trip['days']}",
        f"Travellers: {who}",
        f"Total budget: {trip['budget']:.0f} {trip['currency']} for the whole group and whole trip",
        f"Travel month: {trip['month'] or 'not specified'}",
        *([f"Trip starts on: {trip['start_date']}"] if trip.get("start_date") else []),
        f"Mood of the trip: {trip['mood']}",
        f"Pace: {trip['pace']} ({PACE_TEXT[trip['pace']]})",
        f"Daily hours: start the day at {trip.get('day_start', '08:00')}, finish by {trip.get('day_end', '22:00')}",
        f"Accommodation type: {trip['stay']}",
        "Places: " + ("prefer hidden gems and local favourites, avoid tourist traps"
                      if trip["hidden_gems"] else "include the famous must-see sights"),
        f"Preferred activities: {', '.join(trip['activities']) or 'no preference'}",
    ]
    if trip["travellers"] == "family":
        lines.append("The group includes children, keep everything family friendly.")
    if trip["notes"]:
        lines.append(f"Extra notes from the traveller: {trip['notes']}")
    return "\n".join(lines)


DAY_SCHEMA = """{
  "day": <day number>,
  "title": "<short theme for the day>",
  "schedule": [
    {"start": "<HH:MM, 24-hour>", "end": "<HH:MM, 24-hour>",
     "type": "<one of: food, sight, activity, travel, rest, nightlife>",
     "activity": "<what to do, with the exact real place name, 1 short sentence, e.g. Breakfast at Fabrica Coffee Roasters>",
     "place": "<exact place name only (no street address), searchable on a map, or empty for travel/rest>",
     "cost": <number, what the whole group spends on this slot, 0 if free, NOT accommodation>}
  ],
  "rain_plan": "<what to do instead if it rains, 1 sentence>"
}"""

SCHEDULE_RULES = """Rules for every day's schedule:
- 6 to 10 time slots in time order, no overlaps, with realistic gaps for walking or transport.
- The first slot starts at or after {day_start} and the last slot ends by {day_end}.
- Always include breakfast, lunch and dinner at real, named places.
- When moving between areas, add a short travel slot (metro, tram, bus, taxi or walk) with its real cost.
- The number of main sights/activities follows the pace.
- Every slot cost is a realistic local price for the whole group together (all travellers), not per person."""

SYSTEM_PROMPT = (
    "You are an experienced travel planner. You create realistic, specific itineraries "
    "with real place names. Match the pace, places and atmosphere to the trip mood and "
    "the type of travellers. Use the travel month to consider season and typical weather. "
    "Keep costs realistic for the destination. Reply with JSON only."
)


def to_number(value):
    try:
        return round(float(value or 0))
    except (TypeError, ValueError):
        return 0


def to_minutes(hhmm):
    hours, minutes = hhmm.split(":")
    return int(hours) * 60 + int(minutes)


def from_minutes(total):
    total = max(0, min(total, 23 * 60 + 59))
    return f"{total // 60:02d}:{total % 60:02d}"


def clean_schedule(items):
    """Keep only valid time slots, fix their types and sort them by start time.
    Raises PlannerError with a readable message when a slot is broken."""
    if not isinstance(items, list):
        return []
    slots = []
    for item in items[:MAX_SLOTS]:
        if not isinstance(item, dict):
            continue
        start, end = str(item.get("start", "")).strip()[:5], str(item.get("end", "")).strip()[:5]
        activity = str(item.get("activity", "")).strip()[:160]
        if not TIME_RE.match(start) or not TIME_RE.match(end) or not activity:
            continue
        if to_minutes(end) <= to_minutes(start):
            continue
        slots.append({
            "start": start,
            "end": end,
            "type": pick(item.get("type"), SLOT_TYPES, "activity"),
            "activity": activity,
            "place": str(item.get("place", "")).strip()[:80],
            "cost": max(0, to_number(item.get("cost"))),
        })
    slots.sort(key=lambda s: to_minutes(s["start"]))
    return slots


def schedule_from_old_day(day):
    """Trips saved before the hour-by-hour plan have morning/afternoon/evening text.
    Turn them into three time slots so the same screen and editor work for them."""
    parts = [("09:00", "12:00", "morning"), ("13:00", "17:00", "afternoon"), ("19:00", "22:00", "evening")]
    total = to_number(day.get("estimated_cost"))
    slots = []
    for start, end, key in parts:
        if str(day.get(key, "")).strip():
            slots.append({"start": start, "end": end, "type": "activity",
                          "activity": str(day[key])[:160], "place": "", "cost": 0})
    if slots:
        share = total // len(slots)
        for slot in slots:
            slot["cost"] = share
        slots[-1]["cost"] += total - share * len(slots)
    return slots


def finish_day(day):
    """The day cost is the sum of its time slots."""
    day["estimated_cost"] = sum(slot["cost"] for slot in day["schedule"])
    return day


def fix_overlaps(slots):
    """The AI sometimes lets two slots overlap: start the later one when the earlier one ends
    (same length). Only used for AI plans; when the user edits, the page shows a warning instead."""
    fixed = []
    for slot in slots:
        if fixed and to_minutes(slot["start"]) < to_minutes(fixed[-1]["end"]):
            length = to_minutes(slot["end"]) - to_minutes(slot["start"])
            start = to_minutes(fixed[-1]["end"])
            end = min(start + length, 23 * 60 + 59)
            if end <= start:
                continue
            slot = {**slot, "start": from_minutes(start), "end": from_minutes(end)}
        fixed.append(slot)
    return fixed


def clean_day(day, number):
    """Make sure a day object has every field with the right type."""
    places = day.get("places") if isinstance(day.get("places"), list) else []
    schedule = fix_overlaps(clean_schedule(day.get("schedule")))
    if not schedule:
        schedule = schedule_from_old_day(day)
    if not schedule:
        raise PlannerError("The AI returned a day without a schedule. Please try again.", 502)
    return finish_day({
        "day": number,
        "title": str(day.get("title", f"Day {number}")),
        "schedule": schedule,
        "rain_plan": str(day.get("rain_plan", "")),
        "places": [str(p)[:80] for p in places if str(p).strip()][:6],
    })


def upgrade_plan(plan):
    """Give old saved trips the new hour-by-hour format (nothing changes for new ones)."""
    plan["trip"].setdefault("day_start", "08:00")
    plan["trip"].setdefault("day_end", "22:00")
    for day in plan["days"]:
        if "schedule" not in day:
            day["schedule"] = schedule_from_old_day(day)
            for key in ("morning", "afternoon", "evening"):
                day.pop(key, None)
    return plan


def recalc_budget(plan):
    """Total and over-budget flag are computed here, not trusted from the model."""
    budget = plan["budget"]
    budget["total"] = sum(item["amount"] for item in budget["breakdown"])
    budget["over_budget"] = budget["total"] > budget["limit"]


SLOT_CATEGORY = {"food": "Food", "travel": "Local transport"}  # every other slot type counts as Activities


def sync_budget_with_days(plan):
    """Make Food + Local transport + Activities match the time slots again
    (accommodation does not change), then recompute the total.
    New plans add up the slot costs by slot type. Old saved trips (whose slots
    have no real types) keep their category shares instead."""
    if plan["budget"].get("from_slots"):
        sums = {"Food": 0, "Local transport": 0, "Activities": 0}
        for day in plan["days"]:
            for slot in day["schedule"]:
                sums[SLOT_CATEGORY.get(slot["type"], "Activities")] += slot["cost"]
        by_name = {item["category"].strip().lower(): item for item in plan["budget"]["breakdown"]}
        for category, amount in sums.items():
            item = by_name.get(category.lower())
            if item is None:
                item = {"category": category, "amount": 0, "note": ""}
                plan["budget"]["breakdown"].append(item)
            item["amount"] = amount
        recalc_budget(plan)
        return

    day_total = sum(d["estimated_cost"] for d in plan["days"])
    daily = [item for item in plan["budget"]["breakdown"]
             if item["category"].strip().lower() != "accommodation"]
    if daily:
        old_total = sum(item["amount"] for item in daily)
        if old_total > 0:
            for item in daily:
                item["amount"] = round(item["amount"] * day_total / old_total)
        else:
            for item in daily:
                item["amount"] = 0
        # Put any rounding difference on the biggest category so the sums match exactly
        biggest = max(daily, key=lambda item: item["amount"])
        biggest["amount"] += day_total - sum(item["amount"] for item in daily)
    recalc_budget(plan)


# ---------------------------------------------------------------------------
# Real weather (Open-Meteo, free, no key)
# ---------------------------------------------------------------------------

WEATHER_TEXT = [  # WMO weather codes -> short text
    (0, "Clear sky"), (1, "Mostly sunny"), (2, "Partly cloudy"), (3, "Cloudy"),
    (48, "Fog"), (57, "Drizzle"), (67, "Rain"), (77, "Snow"),
    (82, "Rain showers"), (86, "Snow showers"), (99, "Thunderstorm"),
]


def weather_text(code):
    for limit, text in WEATHER_TEXT:
        if code <= limit:
            return text
    return "Mixed weather"


def get_json(url):
    request_ = urllib.request.Request(url, headers={"User-Agent": "Wayfarer trip planner"})
    with urllib.request.urlopen(request_, timeout=6) as response:
        return json.load(response)


def get_forecast(trip):
    """Real daily forecast for the trip days that fall within the next 16 days.
    Returns a list with one entry per trip day (None for days too far ahead),
    or None when there is no start date, the trip is too far away or the lookup fails."""
    if not trip.get("start_date"):
        return None
    start = date.fromisoformat(trip["start_date"])
    last_forecast_day = date.today() + timedelta(days=FORECAST_DAYS - 1)
    if start > last_forecast_day:
        return None
    end = min(start + timedelta(days=trip["days"] - 1), last_forecast_day)

    try:
        place = None
        for name in (trip["destination"], trip["destination"].split(",")[0]):
            found = get_json("https://geocoding-api.open-meteo.com/v1/search?"
                             + urllib.parse.urlencode({"name": name.strip(), "count": 1}))
            if found.get("results"):
                place = found["results"][0]
                break
        if place is None:
            return None

        data = get_json("https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode({
            "latitude": place["latitude"],
            "longitude": place["longitude"],
            "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
            "timezone": "auto",
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
        }))["daily"]
    except Exception:  # no internet, service down, odd place name... fall back to the month
        return None

    by_date = {}
    for i, day in enumerate(data["time"]):
        if data["temperature_2m_max"][i] is None or data["temperature_2m_min"][i] is None:
            continue
        rain = data["precipitation_probability_max"][i]
        by_date[day] = {
            "date": day,
            "text": weather_text(data["weather_code"][i] or 0),
            "max": round(data["temperature_2m_max"][i]),
            "min": round(data["temperature_2m_min"][i]),
            "rain_chance": rain if rain is not None else 0,
        }
    forecast = [by_date.get((start + timedelta(days=n)).isoformat()) for n in range(trip["days"])]
    return forecast if any(forecast) else None


def forecast_line(number, day):
    return (f"Day {number} ({day['date']}): {day['text']}, {day['min']}-{day['max']} °C, "
            f"{day['rain_chance']}% chance of rain")


# ---------------------------------------------------------------------------
# Auth pages
# ---------------------------------------------------------------------------

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def safe_next(target):
    """Only allow redirects to our own pages."""
    return target if target and target.startswith("/") and not target.startswith("//") else url_for("index")


@app.route("/signup", methods=["GET", "POST"])
def signup():
    if current_user():
        return redirect(url_for("index"))
    error, form = None, {}
    if request.method == "POST":
        form = request.form
        name = form.get("name", "").strip()[:60]
        email = form.get("email", "").strip().lower()[:120]
        password = form.get("password", "")
        if not name:
            error = "Enter your name."
        elif not EMAIL_RE.match(email):
            error = "Enter a valid email address."
        elif len(password) < 8:
            error = "Use at least 8 characters for your password."
        else:
            db = get_db()
            try:
                cur = db.execute(
                    "INSERT INTO users (name, email, password_hash, created_at) VALUES (?, ?, ?, ?)",
                    (name, email, generate_password_hash(password), now()),
                )
                db.commit()
            except sqlite3.IntegrityError:
                error = "An account with this email already exists. Log in instead."
            else:
                session.clear()
                session["user_id"] = cur.lastrowid
                return redirect(url_for("index"))
    return render_template("auth.html", mode="signup", error=error, form=form)


@app.route("/login", methods=["GET", "POST"])
def login():
    if current_user():
        return redirect(url_for("index"))
    error, form = None, {}
    if request.method == "POST":
        form = request.form
        email = form.get("email", "").strip().lower()
        row = get_db().execute("SELECT id, password_hash FROM users WHERE email = ?", (email,)).fetchone()
        if row and check_password_hash(row["password_hash"], form.get("password", "")):
            session.clear()
            session["user_id"] = row["id"]
            return redirect(safe_next(request.args.get("next")))
        error = "That email and password don't match. Try again."
    return render_template("auth.html", mode="login", error=error, form=form)


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ---------------------------------------------------------------------------
# Planner + saved trips pages
# ---------------------------------------------------------------------------

@app.get("/")
@login_required
def index():
    return render_template("index.html", saved_trip=None)


@app.get("/trips")
@login_required
def trips():
    rows = get_db().execute(
        "SELECT id, title, plan_json, updated_at FROM trips WHERE user_id = ? ORDER BY updated_at DESC",
        (current_user()["id"],),
    ).fetchall()
    cards = []
    for row in rows:
        plan = json.loads(row["plan_json"])
        cards.append({"id": row["id"], "title": row["title"], "trip": plan["trip"],
                      "budget": plan["budget"], "updated": row["updated_at"][:10]})
    return render_template("trips.html", trips=cards)


@app.get("/trips/<int:trip_id>")
@login_required
def open_trip(trip_id):
    row = get_trip_row(trip_id)
    plan = upgrade_plan(json.loads(row["plan_json"]))
    plan["id"], plan["title"] = row["id"], row["title"]
    return render_template("index.html", saved_trip=plan)


@app.post("/trips/<int:trip_id>/rename")
@login_required
def rename_trip(trip_id):
    get_trip_row(trip_id)
    title = request.form.get("title", "").strip()[:80]
    if title:
        db = get_db()
        db.execute("UPDATE trips SET title = ?, updated_at = ? WHERE id = ?", (title, now(), trip_id))
        db.commit()
    return redirect(url_for("trips"))


@app.post("/trips/<int:trip_id>/delete")
@login_required
def delete_trip(trip_id):
    get_trip_row(trip_id)
    db = get_db()
    db.execute("DELETE FROM trips WHERE id = ?", (trip_id,))
    db.commit()
    return redirect(url_for("trips"))


MIN_SLOTS = 5      # a planned day with fewer slots than this gets planned again
MAX_REPAIRS = 3    # at most this many extra AI calls per new trip


def plan_one_day(plan, number, tweak=""):
    """Ask the AI for one day of an existing plan (used by "Ask AI to change this day"
    and to fill in days the AI left short in the first answer)."""
    trip = plan["trip"]
    other_days = [f"Day {d['day']}: {d['title']}" for d in plan["days"] if d and d["day"] != number]
    forecast = plan.get("forecast") or []
    day_weather = forecast[number - 1] if number <= len(forecast) else None
    weather_note = (f"\nREAL weather forecast for this day: {forecast_line(number, day_weather)}. "
                    "If rain is likely, plan mostly indoor things.") if day_weather else ""
    if tweak:
        ask = f"Rewrite ONLY day {number} with a fresh plan that does not repeat the other days.\nThe traveller asked for this change: {tweak}"
    elif plan["days"][number - 1]:
        ask = f"Rewrite ONLY day {number} with a fresh plan that does not repeat the other days.\nGive a different but equally good alternative."
    else:
        ask = f"Plan ONLY day {number}, a full day that does not repeat the other days."

    user_prompt = f"""This trip is already planned:
{describe_trip(trip)}{weather_note}

The other days are: {'; '.join(other_days) or 'none'}.
{ask}
Keep the day's cost reasonable for a total budget of {trip['budget']:.0f} {trip['currency']} over {trip['days']} days.
{SCHEDULE_RULES.format(day_start=trip['day_start'], day_end=trip['day_end'])}

Return JSON in exactly this shape:
{DAY_SCHEMA}"""
    return clean_day(ask_llm(SYSTEM_PROMPT, user_prompt), number)


# ---------------------------------------------------------------------------
# REST API
# ---------------------------------------------------------------------------

@app.post("/api/plan")
@login_required
def plan_trip():
    trip = read_trip(request.get_json(silent=True) or {})
    forecast = get_forecast(trip)

    if forecast:
        weather_block = ("\n\nREAL weather forecast for the trip (use it, it is more accurate than the usual "
                         "weather for the month). Put indoor plans on days with a high chance of rain:\n"
                         + "\n".join(forecast_line(n + 1, d) for n, d in enumerate(forecast) if d))
        season_hint = "what the real forecast says for these days and how the plan adapts to it"
    else:
        weather_block = ""
        season_hint = "what the weather is usually like that month and how the plan adapts"

    user_prompt = f"""Plan this trip:
{describe_trip(trip)}{weather_block}

Return JSON in exactly this shape:
{{
  "summary": "<2-3 sentence overview of the trip>",
  "season_note": "<{season_hint}>",
  "budget_breakdown": [
    {{"category": "Accommodation", "amount": <number>, "note": "<short note>"}},
    {{"category": "Food", "amount": <number>, "note": "<short note>"}},
    {{"category": "Local transport", "amount": <number>, "note": "<short note>"}},
    {{"category": "Activities", "amount": <number>, "note": "<short note>"}}
  ],
  "budget_advice": "<if the budget is tight or too low, how to save; otherwise one tip>",
  "days": [ {trip['days']} objects, each like {DAY_SCHEMA} ],
  "tips": ["<3 to 5 short local tips>"]
}}
{SCHEDULE_RULES.format(day_start=trip['day_start'], day_end=trip['day_end'])}
All amounts are for the whole group and the whole trip in {trip['currency']}. Do not include flights to the destination.
Accommodation must be a realistic price for a {trip['stay']} for {trip['days']} nights for this group at this destination.
Price every slot with what it really costs there for this group (real ticket prices, real restaurant prices).
The app adds up Food, Local transport and Activities from the slot costs itself, so focus on correct slot prices."""

    result = ask_llm(SYSTEM_PROMPT, user_prompt)

    days = result.get("days") or []
    if not isinstance(days, list) or not days:
        raise PlannerError("The AI did not return any days. Please try again.", 502)

    breakdown = [{
        "category": str(item.get("category", "Other")),
        "amount": to_number(item.get("amount")),
        "note": str(item.get("note", "")),
    } for item in (result.get("budget_breakdown") or []) if isinstance(item, dict)]

    plan = {
        "trip": trip,
        "summary": str(result.get("summary", "")),
        "season_note": str(result.get("season_note", "")),
        "budget": {
            "breakdown": breakdown,
            "limit": round(trip["budget"]),
            "advice": str(result.get("budget_advice", "")),
            "from_slots": True,  # Food / Local transport / Activities are added up from the time slots
        },
        "days": [],
        "tips": [str(t) for t in (result.get("tips") or [])][:5],
        "forecast": forecast,  # real weather per day, or None when only the month is known
    }
    for n in range(trip["days"]):
        raw = days[n] if n < len(days) and isinstance(days[n], dict) else {}
        try:
            plan["days"].append(clean_day(raw, n + 1))
        except PlannerError:
            plan["days"].append(None)

    # Long trips make the AI cut some days short (or skip them): plan those days again one by one
    repairs = 0
    for n, day in enumerate(plan["days"]):
        if day is None or len(day["schedule"]) < MIN_SLOTS:
            if repairs == MAX_REPAIRS:
                if day is None:
                    raise PlannerError("The AI did not finish the plan. Please try again.", 502)
                continue
            repairs += 1
            try:
                plan["days"][n] = plan_one_day(plan, n + 1)
            except PlannerError:
                if day is None:
                    raise
    sync_budget_with_days(plan)  # day costs come from the slots; the budget split follows them

    # Auto-save to the user's trips
    title = f"{trip['days']} days in {trip['destination']}"
    db = get_db()
    cur = db.execute(
        "INSERT INTO trips (user_id, title, plan_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
        (current_user()["id"], title, json.dumps(plan), now(), now()),
    )
    db.commit()
    plan["id"], plan["title"] = cur.lastrowid, title
    return jsonify(plan)


@app.post("/api/regenerate-day")
@login_required
def regenerate_day():
    data = request.get_json(silent=True) or {}
    try:
        trip_id = int(data.get("trip_id", 0))
        number = int(data.get("day", 0))
    except (TypeError, ValueError):
        raise PlannerError("Invalid trip or day.")

    row = get_trip_row(trip_id)
    plan = upgrade_plan(json.loads(row["plan_json"]))
    if not 1 <= number <= len(plan["days"]):
        raise PlannerError("Invalid day number.")

    tweak = str(data.get("tweak", "")).strip()[:300]
    day = plan_one_day(plan, number, tweak)
    plan["days"][number - 1] = day
    sync_budget_with_days(plan)  # the budget on top follows the new day cost

    db = get_db()
    db.execute("UPDATE trips SET plan_json = ?, updated_at = ? WHERE id = ?", (json.dumps(plan), now(), trip_id))
    db.commit()
    return jsonify({"day": day, "budget": plan["budget"]})


@app.post("/api/update-schedule")
@login_required
def update_schedule():
    """Save the user's own changes to one day's time slots (times, activities, costs)."""
    data = request.get_json(silent=True) or {}
    try:
        trip_id = int(data.get("trip_id", 0))
        number = int(data.get("day", 0))
    except (TypeError, ValueError):
        raise PlannerError("Invalid trip or day.")

    row = get_trip_row(trip_id)
    plan = upgrade_plan(json.loads(row["plan_json"]))
    if not 1 <= number <= len(plan["days"]):
        raise PlannerError("Invalid day number.")

    raw = data.get("schedule")
    if not isinstance(raw, list) or not raw:
        raise PlannerError("A day needs at least one time slot.")
    if len(raw) > MAX_SLOTS:
        raise PlannerError(f"A day can have at most {MAX_SLOTS} time slots.")
    for n, item in enumerate(raw, 1):
        item = item if isinstance(item, dict) else {}
        start, end = str(item.get("start", "")), str(item.get("end", ""))
        if not TIME_RE.match(start) or not TIME_RE.match(end):
            raise PlannerError(f"Slot {n}: use times like 08:00.")
        if to_minutes(end) <= to_minutes(start):
            raise PlannerError(f"Slot {n}: the end time must be after the start time.")
        if not str(item.get("activity", "")).strip():
            raise PlannerError(f"Slot {n}: write what you will do.")

    day = plan["days"][number - 1]
    day["schedule"] = clean_schedule(raw)
    finish_day(day)
    sync_budget_with_days(plan)

    db = get_db()
    db.execute("UPDATE trips SET plan_json = ?, updated_at = ? WHERE id = ?", (json.dumps(plan), now(), trip_id))
    db.commit()
    return jsonify({"day": day, "budget": plan["budget"]})


init_db()

if __name__ == "__main__":
    app.run(debug=True, port=5001)
