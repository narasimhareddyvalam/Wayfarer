// Wayfarer front end: talks to the Flask API and renders the trip route.
// All AI text is inserted with textContent, never innerHTML.

const $ = (id) => document.getElementById(id);

const form = $("trip-form");
const submitBtn = $("submit-btn");
const daysInput = $("days");
const dayTemplate = $("day-template");
const SEGMENT_COLORS = ["#13233f", "var(--accent)", "#4c7bd9", "#9aa8bd", "#e0a43a", "#7d8ba3"];

let currentPlan = null; // last plan returned by the server

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function money(amount, currency) {
  try {
    return new Intl.NumberFormat(undefined, { style: "currency", currency, maximumFractionDigits: 0 }).format(amount);
  } catch {
    return `${Math.round(amount)} ${currency}`;
  }
}

async function postJSON(url, body) {
  const res = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  let data = {};
  try { data = await res.json(); } catch { /* non-JSON error page */ }
  if (res.status === 401) {
    window.location.href = `/login?next=${encodeURIComponent(location.pathname)}`;
  }
  if (!res.ok) throw new Error(data.error || `Request failed (${res.status})`);
  return data;
}

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

let toastTimer;
function toast(message) {
  const t = $("toast");
  t.textContent = message;
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (t.hidden = true), 2600);
}

function showError(message) {
  $("form-error").textContent = message;
  $("form-error").hidden = !message;
}

function setView(view) {
  $("empty-state").hidden = view !== "empty";
  $("loading").hidden = view !== "loading";
  $("plan").hidden = view !== "plan";
}

// ---------------------------------------------------------------------------
// Live form feedback
// ---------------------------------------------------------------------------

function updateDays() {
  const n = Number(daysInput.value);
  $("days-out").textContent = `${n} day${n > 1 ? "s" : ""}`;
  const pct = ((n - daysInput.min) / (daysInput.max - daysInput.min)) * 100;
  daysInput.style.setProperty("--fill", `${pct}%`);
  updatePerDay();
}

function updatePerDay() {
  const budget = Number(form.budget.value);
  const days = Number(daysInput.value);
  $("per-day").textContent = budget > 0
    ? `About ${money(budget / days, form.currency.value)} per day, without flights`
    : "Total for the trip, without flights";
}

daysInput.addEventListener("input", updateDays);
form.budget.addEventListener("input", updatePerDay);
form.currency.addEventListener("change", updatePerDay);
form.querySelectorAll('input[name="mood"]').forEach((r) =>
  r.addEventListener("change", () => (document.documentElement.dataset.mood = r.value))
);

// Group size only matters when not travelling solo
function updateGroup() {
  const solo = form.travellers.value === "solo";
  $("group-size").hidden = solo;
  if (!solo && form.travellers.value === "couple") form.group_size.value = 2;
}
form.querySelectorAll('input[name="travellers"]').forEach((r) => r.addEventListener("change", updateGroup));

// Start date: no past dates, and picking a date also sets the month
const startDate = $("start-date");
const today = new Date();
startDate.min = `${today.getFullYear()}-${String(today.getMonth() + 1).padStart(2, "0")}-${String(today.getDate()).padStart(2, "0")}`;
startDate.addEventListener("change", () => {
  if (!startDate.value) return;
  const monthIndex = Number(startDate.value.slice(5, 7)) - 1;
  form.month.selectedIndex = monthIndex + 1; // option 0 is "Any time"
});

updateDays();

// ---------------------------------------------------------------------------
// Rendering
// ---------------------------------------------------------------------------

// ---- Time helpers (times are stored as "HH:MM", 24-hour) ----
function toMinutes(t) {
  const [h, m] = t.split(":").map(Number);
  return h * 60 + m;
}
function toHHMM(total) {
  const n = Math.max(0, Math.min(total, 23 * 60 + 59));
  return `${String(Math.floor(n / 60)).padStart(2, "0")}:${String(n % 60).padStart(2, "0")}`;
}
function clock(t) {
  const [h, m] = t.split(":").map(Number);
  return { text: `${((h + 11) % 12) + 1}:${String(m).padStart(2, "0")}`, ampm: h < 12 ? "AM" : "PM" };
}
function timeRange(start, end) {
  const a = clock(start), b = clock(end);
  return a.ampm === b.ampm ? `${a.text}–${b.text} ${b.ampm}` : `${a.text} ${a.ampm} – ${b.text} ${b.ampm}`;
}

const SLOT_ICONS = {
  food: '<path d="M7 3v18M4 3v5a3 3 0 0 0 6 0V3M17 21V3c-2.2 0-4 2.5-4 6s1.3 4.5 4 4.5"/>',
  sight: '<path d="M3 21h18M5 21V10l7-5 7 5v11M9.5 21v-6h5v6"/>',
  activity: '<path d="M5 21V4h12l-2.5 4L17 12H5"/>',
  travel: '<circle cx="6" cy="18" r="2"/><circle cx="18" cy="6" r="2"/><path d="M8 18h5a3 3 0 0 0 0-6h-2a3 3 0 0 1 0-6h5"/>',
  rest: '<path d="M4 9h12v4a5 5 0 0 1-5 5H9a5 5 0 0 1-5-5zM16 10h1.5a2.5 2.5 0 0 1 0 5H16M8 3v3M12 3v3"/>',
  nightlife: '<path d="M9 18V6l10-2v12"/><circle cx="6.5" cy="18" r="2.5"/><circle cx="16.5" cy="16" r="2.5"/>',
};
const PIN = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 21s-7-6.2-7-11.5a7 7 0 0 1 14 0C19 14.8 12 21 12 21z"/><circle cx="12" cy="9.5" r="2.5"/></svg>';

function mapLink(query) {
  const destination = currentPlan ? currentPlan.trip.destination : "";
  const a = el("a", "map-link");
  a.href = `https://www.google.com/maps/search/?api=1&query=${encodeURIComponent(`${query}, ${destination}`)}`;
  a.target = "_blank";
  a.rel = "noopener";
  a.title = "Open on the map";
  a.setAttribute("aria-label", `Open ${query} on the map`);
  a.innerHTML = PIN;
  return a;
}

function renderSlot(slot, currency) {
  const li = el("li", `slot-row type-${slot.type}`);
  li.append(el("span", "slot-time", timeRange(slot.start, slot.end)));
  const icon = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  icon.setAttribute("viewBox", "0 0 24 24");
  icon.setAttribute("aria-hidden", "true");
  icon.classList.add("slot-icon");
  icon.innerHTML = SLOT_ICONS[slot.type] || SLOT_ICONS.activity;
  li.append(icon);
  const what = el("div", "slot-what");
  what.append(el("span", "", slot.activity)); // AI text added as text, not HTML
  if (slot.type !== "travel" && slot.type !== "rest") what.append(mapLink(slot.place || slot.activity));
  li.append(what);
  li.append(el("span", "slot-cost", slot.cost > 0 ? money(slot.cost, currency) : "free"));
  return li;
}

// ---- Schedule editor ----
function editorRow(slot) {
  const li = el("li", "editor-row");
  li.dataset.type = slot.type || "activity";
  li.dataset.place = slot.place || "";
  li.dataset.activity = slot.activity || "";
  const time = (cls, value, label) => {
    const input = el("input", cls);
    input.type = "time";
    input.value = value;
    input.dataset.prev = value;
    input.required = true;
    input.setAttribute("aria-label", label);
    return input;
  };
  const what = el("input", "activity");
  what.type = "text";
  what.value = slot.activity || "";
  what.placeholder = "e.g. Breakfast at a local café";
  what.maxLength = 160;
  what.setAttribute("aria-label", "What you'll do");
  const cost = el("input", "cost");
  cost.type = "number";
  cost.min = "0";
  cost.step = "1";
  cost.value = slot.cost || 0;
  cost.setAttribute("aria-label", "Cost");
  const remove = el("button", "remove-slot", "×");
  remove.type = "button";
  remove.setAttribute("aria-label", "Remove this time slot");
  li.append(time("start", slot.start, "Start time"), time("end", slot.end, "End time"), what, cost, remove);
  return li;
}

function checkEditor(card) {
  const rows = [...card.querySelectorAll(".editor-row")];
  let problem = "", warning = "";
  rows.forEach((row, i) => {
    const start = row.querySelector(".start").value, end = row.querySelector(".end").value;
    const bad = !start || !end || toMinutes(end) <= toMinutes(start);
    const prevEnd = i > 0 ? rows[i - 1].querySelector(".end").value : "";
    const overlap = !bad && prevEnd && toMinutes(start) < toMinutes(prevEnd);
    row.classList.toggle("bad", bad);
    row.classList.toggle("overlap", !!overlap);
    if (bad && !problem) problem = `Slot ${i + 1}: the end time must be after the start time.`;
    if (overlap && !warning) warning = `Slot ${i + 1} starts before slot ${i} ends.`;
  });
  if (!rows.length) problem = "Add at least one time slot.";
  const box = card.querySelector(".editor-error");
  box.textContent = problem || warning;
  box.classList.toggle("warn", !problem && !!warning);
  box.hidden = !(problem || warning);
  card.querySelector(".save-edit").disabled = !!problem;
}

function openEditor(card, day) {
  card.querySelector(".editor-rows").replaceChildren(...day.schedule.map(editorRow));
  card.classList.add("editing");
  card.querySelector(".schedule-editor").hidden = false;
  checkEditor(card);
}

function closeEditor(card) {
  card.classList.remove("editing");
  card.querySelector(".schedule-editor").hidden = true;
}

function setupEditor(card) {
  const rowsEl = card.querySelector(".editor-rows");

  // Moving a time pushes every later slot by the same amount
  rowsEl.addEventListener("change", (e) => {
    const input = e.target;
    if (!input.matches(".start, .end") || !input.value || !input.dataset.prev) return checkEditor(card);
    const rows = [...rowsEl.children];
    const index = rows.indexOf(input.closest(".editor-row"));
    const delta = toMinutes(input.value) - toMinutes(input.dataset.prev);
    input.dataset.prev = input.value;
    if (delta) {
      if (input.classList.contains("start")) {
        const end = rows[index].querySelector(".end"); // keep the slot's length
        end.value = toHHMM(toMinutes(end.value) + delta);
        end.dataset.prev = end.value;
      }
      for (const row of rows.slice(index + 1)) {
        for (const cls of [".start", ".end"]) {
          const t = row.querySelector(cls);
          t.value = toHHMM(toMinutes(t.value) + delta);
          t.dataset.prev = t.value;
        }
      }
    }
    checkEditor(card);
  });

  rowsEl.addEventListener("click", (e) => {
    if (!e.target.matches(".remove-slot")) return;
    e.target.closest(".editor-row").remove();
    checkEditor(card);
  });

  card.querySelector(".add-slot").addEventListener("click", () => {
    const rows = [...rowsEl.children];
    const lastEnd = rows.length ? toMinutes(rows[rows.length - 1].querySelector(".end").value || "12:00") : 9 * 60;
    const start = toHHMM(lastEnd + 30);
    const row = editorRow({ start, end: toHHMM(toMinutes(start) + 60), activity: "", cost: 0 });
    rowsEl.append(row);
    row.querySelector(".activity").focus();
    checkEditor(card);
  });

  card.querySelector(".cancel-edit").addEventListener("click", () => closeEditor(card));

  card.querySelector(".save-edit").addEventListener("click", async () => {
    checkEditor(card);
    if (card.querySelector(".save-edit").disabled) return;
    const schedule = [...rowsEl.children].map((row) => {
      const activity = row.querySelector(".activity").value.trim();
      return {
        start: row.querySelector(".start").value,
        end: row.querySelector(".end").value,
        activity,
        cost: Number(row.querySelector(".cost").value) || 0,
        type: row.dataset.type || "activity",
        // if the user rewrote the activity, the old place name may be wrong now
        place: activity === row.dataset.activity ? row.dataset.place : "",
      };
    });
    const empty = schedule.findIndex((s) => !s.activity);
    if (empty >= 0) {
      const box = card.querySelector(".editor-error");
      box.textContent = `Slot ${empty + 1}: write what you will do.`;
      box.classList.remove("warn");
      box.hidden = false;
      return;
    }
    const number = Number(card.dataset.day);
    card.classList.add("updating");
    try {
      const { day, budget } = await postJSON("/api/update-schedule", { trip_id: currentPlan.id, day: number, schedule });
      currentPlan.days[number - 1] = day;
      currentPlan.budget = budget;
      const fresh = renderDay(day, currentPlan.trip.currency);
      fresh.classList.add("fresh");
      card.replaceWith(fresh);
      renderBudget(budget, currentPlan.trip.currency);
      toast(`Day ${number} saved`);
    } catch (err) {
      card.classList.remove("updating");
      toast(err.message);
    }
  });
}

function renderDay(day, currency) {
  const card = dayTemplate.content.firstElementChild.cloneNode(true);
  card.dataset.day = day.day;
  card.querySelector(".stop-num").textContent = day.day;
  card.querySelector(".stop-title").textContent = day.title;
  card.querySelector(".stop-cost").textContent = `≈ ${money(day.estimated_cost, currency)}`;
  card.querySelector(".schedule").replaceChildren(...(day.schedule || []).map((s) => renderSlot(s, currency)));
  card.querySelector(".rain-text").textContent = day.rain_plan;

  // Real forecast for this day (only when the trip starts within 16 days)
  const weather = currentPlan && currentPlan.forecast ? currentPlan.forecast[day.day - 1] : null;
  const weatherEl = card.querySelector(".stop-weather");
  if (weather) {
    weatherEl.textContent = `Forecast: ${weather.text} · ${weather.min}–${weather.max}°C · ${weather.rain_chance}% chance of rain`;
    weatherEl.classList.toggle("wet", weather.rain_chance >= 50);
    weatherEl.hidden = false;
  }

  // Older saved trips have no place per slot: show their places as map chips
  const slotsHavePlaces = (day.schedule || []).some((s) => s.place);
  const destination = currentPlan ? currentPlan.trip.destination : "";
  card.querySelector(".places").replaceChildren(
    ...(slotsHavePlaces ? [] : day.places || []).map((place) => {
      const li = el("li");
      const a = el("a");
      a.href = `https://www.google.com/maps/search/?api=1&query=${encodeURIComponent(`${place}, ${destination}`)}`;
      a.target = "_blank";
      a.rel = "noopener";
      a.innerHTML = PIN;
      a.append(place); // place name added as text, not HTML
      li.appendChild(a);
      return li;
    })
  );

  card.querySelector(".edit-btn").addEventListener("click", () => openEditor(card, day));
  setupEditor(card);

  const changeBtn = card.querySelector(".change-btn");
  const tweakForm = card.querySelector(".tweak-form");
  changeBtn.addEventListener("click", () => {
    const open = tweakForm.hidden;
    tweakForm.hidden = !open;
    changeBtn.setAttribute("aria-expanded", String(open));
    changeBtn.textContent = open ? "Cancel" : "Ask AI to change this day";
    if (open) tweakForm.querySelector("input").focus();
  });
  tweakForm.addEventListener("submit", (e) => {
    e.preventDefault();
    regenerateDay(card);
  });
  return card;
}

function renderBudget(budget, cur) {
  const panel = $("budget");
  panel.classList.toggle("over", budget.over_budget);

  const total = money(budget.total, cur);
  const limit = money(budget.limit, cur);
  const status = $("budget-total");
  status.replaceChildren();
  status.append(el("strong", "", total), ` of ${limit}`);
  if (budget.over_budget) status.append(` · ${money(budget.total - budget.limit, cur)} over`);
  else if (budget.limit > budget.total) status.append(` · ${money(budget.limit - budget.total, cur)} to spare`);

  // Bar is scaled to whichever is bigger, the plan or the budget
  const scale = Math.max(budget.total, budget.limit) || 1;
  const segments = $("budget-segments");
  const legend = $("budget-legend");
  segments.replaceChildren();
  legend.replaceChildren();
  segments.style.width = `${(budget.total / scale) * 100}%`;
  $("budget-limit").style.left = `calc(${(budget.limit / scale) * 100}% - 1px)`;

  budget.breakdown.forEach((item, i) => {
    const color = SEGMENT_COLORS[i % SEGMENT_COLORS.length];
    const seg = el("span");
    seg.style.background = color;
    seg.style.flexGrow = item.amount || 0;
    seg.title = `${item.category}: ${money(item.amount, cur)}`;
    segments.appendChild(seg);

    const li = el("li");
    const dot = el("span", "dot");
    dot.style.background = color;
    li.append(dot, el("span", "cat", item.category), el("span", "amt", money(item.amount, cur)));
    if (item.note) li.append(el("span", "note", item.note));
    // Hovering a legend row highlights its slice of the bar
    li.addEventListener("mouseenter", () => { seg.classList.add("hot"); $("budget-bar").classList.add("dim"); });
    li.addEventListener("mouseleave", () => { seg.classList.remove("hot"); $("budget-bar").classList.remove("dim"); });
    legend.appendChild(li);
  });

  $("budget-advice").textContent = budget.advice;
  $("budget-advice").hidden = !budget.advice;
}

function renderPlan(plan) {
  const { trip } = plan;
  const cur = trip.currency;

  $("plan-title").textContent = trip.destination;
  const facts = $("plan-facts");
  const who = trip.travellers === "solo" ? "Solo" : `${trip.group_size} people, ${trip.travellers}`;
  facts.replaceChildren(
    el("li", "", `${trip.days} day${trip.days > 1 ? "s" : ""}`),
    el("li", "mood-fact", trip.mood),
    el("li", "", who),
    el("li", "", `${trip.pace} pace`),
    el("li", "", trip.stay),
    ...(trip.hidden_gems ? [el("li", "", "Hidden gems")] : []),
    ...(trip.month ? [el("li", "", trip.month)] : [])
  );
  $("plan-summary").textContent = plan.summary;
  $("plan-season").textContent = plan.season_note;
  $("plan-season").hidden = !plan.season_note;

  renderBudget(plan.budget, cur);
  $("route").replaceChildren(...plan.days.map((d) => renderDay(d, cur)));

  $("tips").replaceChildren(...plan.tips.map((t) => el("li", "", t)));
  $("tips-section").hidden = plan.tips.length === 0;

  // Reset rain mode for a new plan
  $("rain-toggle").checked = false;
  document.body.classList.remove("raining");
}

// ---------------------------------------------------------------------------
// Actions
// ---------------------------------------------------------------------------

function readForm() {
  const fd = new FormData(form);
  return {
    destination: fd.get("destination").trim(),
    days: fd.get("days"),
    month: fd.get("month"),
    start_date: fd.get("start_date"),
    day_start: fd.get("day_start"),
    day_end: fd.get("day_end"),
    budget: fd.get("budget"),
    currency: fd.get("currency"),
    mood: fd.get("mood"),
    travellers: fd.get("travellers"),
    group_size: fd.get("group_size"),
    pace: fd.get("pace"),
    stay: fd.get("stay"),
    hidden_gems: fd.get("hidden_gems") === "on",
    activities: fd.getAll("activities"),
    notes: fd.get("notes"),
  };
}

// Put a saved trip's settings back into the form
function fillForm(trip) {
  form.destination.value = trip.destination;
  form.days.value = trip.days;
  form.budget.value = trip.budget;
  form.currency.value = trip.currency;
  form.month.value = trip.month || "";
  form.start_date.value = trip.start_date || "";
  form.day_start.value = trip.day_start || "08:00";
  form.day_end.value = trip.day_end || "22:00";
  form.stay.value = trip.stay;
  form.notes.value = trip.notes || "";
  form.hidden_gems.checked = !!trip.hidden_gems;
  for (const name of ["mood", "travellers", "pace"]) {
    const input = form.querySelector(`input[name="${name}"][value="${trip[name]}"]`);
    if (input) input.checked = true;
  }
  form.group_size.value = trip.group_size || 2;
  form.querySelectorAll('input[name="activities"]').forEach((c) => (c.checked = trip.activities.includes(c.value)));
  document.documentElement.dataset.mood = trip.mood;
  updateDays();
  updateGroup();
}

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  showError("");

  const trip = readForm();
  if (!trip.destination) { form.destination.focus(); return showError("Add a destination to plan your trip."); }
  if (!(Number(trip.budget) > 0)) { form.budget.focus(); return showError("Add your total budget, for example 1200."); }

  submitBtn.disabled = true;
  submitBtn.textContent = "Planning…";
  $("loading-text").textContent = `Planning ${trip.days} day${trip.days > 1 ? "s" : ""} in ${trip.destination}…`;
  setView("loading");
  if (window.innerWidth <= 900) $("results").scrollIntoView({ behavior: "smooth" });

  try {
    currentPlan = await postJSON("/api/plan", trip);
    renderPlan(currentPlan);
    setView("plan");
    const planEl = $("plan");
    planEl.classList.remove("reveal");
    void planEl.offsetWidth; // restart the reveal animation
    planEl.classList.add("reveal");
    // The server auto-saves the plan; point the address bar at it
    history.replaceState(null, "", `/trips/${currentPlan.id}`);
    toast("Saved to My trips");
  } catch (err) {
    showError(err.message);
    setView(currentPlan ? "plan" : "empty");
  } finally {
    submitBtn.disabled = false;
    submitBtn.textContent = "Plan my trip";
  }
});

async function regenerateDay(card) {
  if (!currentPlan || card.classList.contains("updating")) return;
  const number = Number(card.dataset.day);
  const tweak = card.querySelector(".tweak").value.trim();

  card.classList.add("updating");
  try {
    const { day, budget } = await postJSON("/api/regenerate-day", {
      trip_id: currentPlan.id,
      day: number,
      tweak,
    });
    currentPlan.days[number - 1] = day;
    const fresh = renderDay(day, currentPlan.trip.currency);
    fresh.classList.add("fresh");
    card.replaceWith(fresh);
    // The server re-adds the budget with the new day cost
    if (budget) {
      currentPlan.budget = budget;
      renderBudget(budget, currentPlan.trip.currency);
    }
    toast(`Day ${number} updated · budget updated`);
  } catch (err) {
    card.classList.remove("updating");
    toast(err.message);
  }
}

$("rain-toggle").addEventListener("change", (e) => {
  document.body.classList.toggle("raining", e.target.checked);
  toast(e.target.checked ? "Showing the rainy-day plan for every day" : "Back to the sunny plan");
});

$("print-btn").addEventListener("click", () => window.print());

$("copy-btn").addEventListener("click", async () => {
  if (!currentPlan) return;
  const { trip, days, budget } = currentPlan;
  const cur = trip.currency;
  const lines = [`${trip.destination} — ${trip.days} days (${trip.mood})`, "", currentPlan.summary, ""];
  for (const d of days) {
    lines.push(`Day ${d.day}: ${d.title} (≈ ${money(d.estimated_cost, cur)})`);
    for (const slot of d.schedule || []) lines.push(`  ${timeRange(slot.start, slot.end)}  ${slot.activity}`);
    lines.push(`  If it rains: ${d.rain_plan}`, "");
  }
  lines.push(`Budget: ${money(budget.total, cur)} of ${money(budget.limit, cur)}`);
  budget.breakdown.forEach((b) => lines.push(`  ${b.category}: ${money(b.amount, cur)}`));
  try {
    await navigator.clipboard.writeText(lines.join("\n"));
    toast("Plan copied");
  } catch {
    toast("Couldn't copy — your browser blocked clipboard access");
  }
});

// Opening a saved trip from My trips: the server embeds it in the page
const saved = JSON.parse($("saved-trip").textContent || "null");
if (saved) {
  currentPlan = saved;
  fillForm(saved.trip);
  renderPlan(saved);
  setView("plan");
}
