"""
scripts/ai_coaching.py
Weekly AI coaching review. Runs on Saturday syncs, from "Run AI Analysis Now" /
coach notes (coach_note.yml), and on the first sync after the athlete comes
back from a training break (sync.yml calls --check-return).

  1. Training continuity, worked out deterministically from Garmin data (no AI):
     days since the last swim/bike/run, per-discipline gaps, whether the watch
     is still syncing sleep/body battery (a real break vs a broken sync), and
     the athlete's pre-break baseline load.
  2. Claude gets the last 14 days of sessions (plus, during or right after a
     break, the 4 weeks leading up to it), wellness, the next 4 weeks of plan,
     races and athlete notes. It returns an assessment, suggestions and session
     changes. After a break the changes are a progressive return-to-training
     rebuild from that baseline, not the plan's current progression.
  3. apply_coaching.py then applies the changes to plan_full.json.

  python scripts/ai_coaching.py                  # full analysis
  python scripts/ai_coaching.py --check-return   # sync.yml: RETURN_FROM_BREAK -> $GITHUB_ENV

Requires secret:  ANTHROPIC_API_KEY
Reads:            data/activities.json, data/wellness.json, data/plan_full.json,
                  data/races.json, data/athlete_notes.json, data/ai_coaching.json
Writes:           data/ai_coaching.json
"""

import json
import math
import os
import re
import sys
import datetime as dt
import urllib.request
import urllib.error
from pathlib import Path

# ── Config ───────────────────────────────────────────────────────────────────
ACTIVITIES_FILE    = Path("data/activities.json")
WELLNESS_FILE      = Path("data/wellness.json")
PLAN_FULL_FILE     = Path("data/plan_full.json")
PLAN_SESSIONS_FILE = Path("data/plan_sessions.json")
COACHING_FILE      = Path("data/ai_coaching.json")
RACES_FILE         = Path("data/races.json")
ATHLETE_NOTES_FILE = Path("data/athlete_notes.json")

MODEL      = "claude-sonnet-4-6"   # good balance of quality vs cost
MAX_TOKENS = 8000                  # a 4-week rebuild can run to ~30 session changes

# Training-continuity thresholds
ANALYSIS_DAYS         = 14  # session-by-session window shown to Claude
BASELINE_DAYS         = 28  # pre-break baseline: the 4 weeks up to the break
BREAK_MIN_DAYS        = 7   # this many days without a swim/bike/run = a break
WELLNESS_FRESH_DAYS   = 2   # sleep/body battery this recent = watch still syncing
STALE_DISCIPLINE_DAYS = 14  # one planned discipline untouched this long = its own gap
FALSE_START_MAX       = 2   # a "return" this short, then another break = one long break

ENDURANCE = ("swimming", "cycling", "running")

# Garmin typeKey -> plan discipline (kept in step with build_dashboard.py)
GARMIN_TYPE_MAP = {
    "lap_swimming": "swimming", "open_water_swimming": "swimming", "swimming": "swimming",
    "road_biking": "cycling", "cycling": "cycling", "indoor_cycling": "cycling",
    "virtual_ride": "cycling", "gravel_cycling": "cycling", "mountain_biking": "cycling",
    "running": "running", "treadmill_running": "running", "trail_running": "running",
    "indoor_running": "running", "strength_training": "strength_training",
    "fitness_equipment": "strength_training",
}


# ── Loaders ──────────────────────────────────────────────────────────────────
def load_json(path):
    return json.loads(path.read_text()) if path.exists() else {}


def load_athlete_notes(days=14, today=None):
    """Load athlete-reported context notes from the last N days
    (illness, travel, life stress, etc — entered via the website)."""
    if not ATHLETE_NOTES_FILE.exists():
        return []
    try:
        notes = json.loads(ATHLETE_NOTES_FILE.read_text()).get("notes", [])
    except Exception:
        return []
    cutoff = ((today or dt.date.today()) - dt.timedelta(days=days)).isoformat()
    recent = [n for n in notes if n.get("date", "") >= cutoff]
    return sorted(recent, key=lambda n: n.get("date", ""))


def load_races():
    """Load races from data/races.json, soonest first."""
    if not RACES_FILE.exists():
        print("WARNING: data/races.json not found.")
        return []
    try:
        raw = json.loads(RACES_FILE.read_text())
    except Exception as e:
        print(f"WARNING: could not parse races.json: {e}")
        return []
    out = []
    for r in raw:
        try:
            dt.date.fromisoformat(r["date"])
            out.append(r)
        except Exception:
            print(f"WARNING: skipping malformed race {r!r}")
    return sorted(out, key=lambda x: x["date"])


# ── Helpers ───────────────────────────────────────────────────────────────────
def _num(x):
    """float, or None for missing / NaN / inf (Garmin stores NaN for absent fields)."""
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) or math.isinf(f) else f


def discipline_of(type_key):
    """Garmin activity typeKey -> plan discipline name."""
    t = (type_key or "").lower()
    if t in GARMIN_TYPE_MAP:
        return GARMIN_TYPE_MAP[t]
    if "swim" in t:
        return "swimming"
    if "cycl" in t or "bik" in t or "ride" in t:
        return "cycling"
    if "run" in t:
        return "running"
    if "strength" in t:
        return "strength_training"
    return "other"


def _fmt(d):
    """Human date, e.g. '3 Oct'."""
    if isinstance(d, str):
        d = dt.date.fromisoformat(d)
    return f"{d.day} {d.strftime('%b')}"


def session_rows(acts_store, today=None):
    """Every recorded session as a compact row, oldest first."""
    today = today or dt.date.today()
    parsed = []
    for a in (acts_store or {}).values():
        if not isinstance(a, dict):
            continue
        try:
            start = dt.datetime.strptime(str(a.get("start")), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        if start.date() > today:
            continue
        disc  = discipline_of(a.get("type"))
        dur_s = _num(a.get("duration_s"))
        dist  = _num(a.get("distance_m"))
        speed = _num(a.get("avg_pace"))          # Garmin averageSpeed, m/s
        hr, power, load = (_num(a.get(k)) for k in ("avg_hr", "avg_power", "training_load"))
        pace = None
        if speed and speed > 0:
            if disc == "swimming":
                s100 = 100 / speed
                pace = f"{int(s100) // 60}:{int(s100) % 60:02d}/100m"
            elif disc == "cycling":
                pace = f"{speed * 3.6:.1f}km/h"
            else:
                skm = 1000 / speed
                pace = f"{int(skm) // 60}:{int(skm) % 60:02d}/km"
        parsed.append((start, {
            "date":          start.date().isoformat(),
            "discipline":    disc,
            "type":          a.get("type"),
            "duration_min":  round(dur_s / 60) if dur_s else None,
            "distance_km":   round(dist / 1000, 1) if dist else None,
            "avg_hr":        round(hr) if hr else None,
            "avg_pace":      pace,
            "avg_power_w":   round(power) if power else None,
            "training_load": round(load) if load else None,
        }))
    parsed.sort(key=lambda p: p[0])
    return [row for _, row in parsed]


# ── Training continuity (deterministic — no AI) ─────────────────────────────
def _last_watch_date(wellness_store, today):
    """Latest day with a real sleep/body-battery value. fetch_garmin.py writes an
    entry for every day it asks about (all None when nothing came back), so the
    key alone proves nothing."""
    last = None
    for day, vals in (wellness_store or {}).items():
        try:
            d = dt.date.fromisoformat(day)
        except (TypeError, ValueError):
            continue
        if d > today or not isinstance(vals, dict):
            continue
        if any(_num(v) is not None for v in vals.values()) and (last is None or d > last):
            last = d
    return last


def _severity(days):
    if days < 14:
        return "short"
    if days < 28:
        return "moderate"
    return "extended"


def _rebuild_weeks(days):
    """How long the progressive return should last for a break of `days`."""
    if days < 14:
        return 1
    if days < 28:
        return 2
    if days < 42:
        return 3
    return 4


def _stale_txt(s):
    name = {"swimming": "swim", "cycling": "bike", "running": "run"}.get(s["discipline"], s["discipline"])
    return f"no {name} for {s['days_ago']} days" if s["days_ago"] is not None else f"no {name} on record"


def detect_training_gap(rows, wellness_store, planned_disciplines=None, today=None):
    """Training-continuity status from Garmin data alone.

    phase:
      active      a swim/bike/run in the last 7 days and no unfinished rebuild
      on_break    7+ days since the last swim/bike/run
      returning   a break ended recently and its rebuild period isn't over yet
      no_history  no swim/bike/run on record at all

    Sleep/body-battery data is the cross-check: if the watch kept syncing those,
    the break is real. If everything stopped, the watch wasn't worn or the Garmin
    sync broke, and the data alone can't say which.
    """
    today = today or dt.date.today()
    endurance = [r for r in rows if r["discipline"] in ENDURANCE]
    dates = sorted({dt.date.fromisoformat(r["date"]) for r in endurance})
    last_by = {}
    for r in endurance:
        d = dt.date.fromisoformat(r["date"])
        if d > last_by.get(r["discipline"], dt.date.min):
            last_by[r["discipline"]] = d
    watch = _last_watch_date(wellness_store, today)

    gap = {
        "as_of":                   today.isoformat(),
        "phase":                   "active",
        "last_session":            None,
        "days_since_last_session": None,
        "last_by_discipline":      {k: {"date": v.isoformat(), "days_ago": (today - v).days}
                                    for k, v in sorted(last_by.items())},
        "last_watch_data":         watch.isoformat() if watch else None,
        "days_since_watch_data":   (today - watch).days if watch else None,
        "watch_syncing":           bool(watch and (today - watch).days <= WELLNESS_FRESH_DAYS),
        "break_start":             None,   # last swim/bike/run before the break
        "break_days":              None,
        "severity":                None,   # short | moderate | extended
        "returned_on":             None,
        "sessions_since_return":   0,
        "false_start_sessions":    0,      # lone sessions inside the break
        "rebuild_weeks":           None,
        "rebuild_week":            None,
        "stale_disciplines":       [],
        "headline":                "",
        "data_note":               "",
    }

    if not dates:
        gap["phase"] = "no_history"
        gap["headline"] = "No swim, bike or run sessions on record"
        gap["data_note"] = ("Garmin has no swim/bike/run history to assess. If you've been "
                            "training, check the Garmin sync.")
        return gap

    last  = dates[-1]
    since = (today - last).days
    gap["last_session"] = last.isoformat()
    gap["days_since_last_session"] = since

    # Gaps of 7+ days between consecutive swim/bike/run days, oldest first;
    # when on a break right now, the last one is still open.
    gaps = [(a, b) for a, b in zip(dates, dates[1:]) if (b - a).days >= BREAK_MIN_DAYS]
    if since >= BREAK_MIN_DAYS:
        gaps.append((last, None))
    # A "return" of only 1-2 sessions followed by another 7+ day gap is a false
    # start: treat the whole stretch as one break, so the rebuild is sized from
    # the fitness before it, not from the false start.
    merged = []   # [last session before, first session after (None = ongoing), false-start sessions]
    for a, b in gaps:
        if merged:
            prev_b = merged[-1][1]
            between = sum(1 for r in endurance if prev_b.isoformat() <= r["date"] <= a.isoformat())
            if between <= FALSE_START_MAX:
                merged[-1][1] = b
                merged[-1][2] += between
                continue
        merged.append([a, b, 0])

    if merged and merged[-1][1] is None:
        a, _, false_start = merged[-1]
        brk = (today - a).days
        gap.update(phase="on_break", break_start=a.isoformat(), break_days=brk,
                   severity=_severity(brk), rebuild_weeks=_rebuild_weeks(brk),
                   false_start_sessions=false_start)
        if false_start:
            gap["headline"] = (f"{since} days since your last swim/bike/run, and only {false_start} "
                               f"session{'s' if false_start > 1 else ''} since {_fmt(a)} — "
                               f"{gap['severity']} break")
        else:
            gap["headline"] = (f"No swim, bike or run for {brk} days "
                               f"(last: {_fmt(a)}) — {gap['severity']} break")
        if gap["watch_syncing"]:
            gap["data_note"] = (f"Your watch has synced sleep/body-battery data up to {_fmt(watch)}, "
                                "so it's being worn: this is a real break, not a sync fault.")
        elif watch is None:
            gap["data_note"] = ("No sleep/body-battery data to cross-check, so a real break "
                                "can't be told apart from a broken Garmin sync.")
        elif (watch - last).days > 3:
            gap["data_note"] = (f"Your watch kept syncing sleep data until {_fmt(watch)} with no "
                                "workouts, so the break is real at least until then. Nothing at all "
                                f"has synced since {_fmt(watch)}: if you've been wearing the watch, "
                                "the Garmin sync is broken.")
        else:
            gap["data_note"] = (f"No Garmin data of any kind since {_fmt(watch)}. Sleep and workouts "
                                "stopped together, so either the watch isn't being worn or the "
                                "Garmin sync is broken.")
    else:
        # Returning: a finished break whose rebuild period is still running.
        # If more than one qualifies, the longest break governs.
        still_rebuilding = []
        for a, b, fs in merged:
            brk = (b - a).days
            if (today - b).days < _rebuild_weeks(brk) * 7:
                still_rebuilding.append((brk, b, a, fs))
        if still_rebuilding:
            brk, b, a, fs = max(still_rebuilding)
            weeks, into = _rebuild_weeks(brk), (today - b).days
            gap.update(phase="returning", break_start=a.isoformat(), break_days=brk,
                       severity=_severity(brk), returned_on=b.isoformat(),
                       sessions_since_return=sum(1 for r in endurance if r["date"] >= b.isoformat()),
                       false_start_sessions=fs, rebuild_weeks=weeks, rebuild_week=into // 7 + 1)
            gap["headline"] = (f"Back since {_fmt(b)} after a {brk}-day break — "
                               f"rebuild week {gap['rebuild_week']} of {weeks}")

    # A single discipline can lapse while the others carry on (e.g. an injury
    # that stops running but not swimming). Only planned disciplines count.
    if gap["phase"] in ("active", "returning"):
        for d in ENDURANCE:
            if planned_disciplines is not None and d not in planned_disciplines:
                continue
            ld  = last_by.get(d)
            ago = (today - ld).days if ld else None
            if ago is None or ago >= STALE_DISCIPLINE_DAYS:
                gap["stale_disciplines"].append(
                    {"discipline": d, "last": ld.isoformat() if ld else None, "days_ago": ago})
        if gap["stale_disciplines"] and gap["phase"] == "active":
            gap["headline"] = "Discipline gap: " + "; ".join(_stale_txt(s) for s in gap["stale_disciplines"])
    return gap


def load_summary(rows, days):
    """Per-discipline totals and weekly averages over a `days`-long window."""
    weeks = max(days / 7, 1)
    out = {}
    for r in rows:
        d = r["discipline"]
        if d == "other":
            continue
        t = out.setdefault(d, {"sessions": 0, "minutes": 0, "km": 0.0,
                               "longest_min": 0, "longest_km": 0.0})
        mins, km = r.get("duration_min") or 0, r.get("distance_km") or 0
        t["sessions"]   += 1
        t["minutes"]    += mins
        t["km"]          = round(t["km"] + km, 1)
        t["longest_min"] = max(t["longest_min"], mins)
        t["longest_km"]  = max(t["longest_km"], km)
    for t in out.values():
        t["per_week"] = {"sessions": round(t["sessions"] / weeks, 1),
                         "minutes":  round(t["minutes"] / weeks),
                         "km":       round(t["km"] / weeks, 1)}
    return out


def prebreak_baseline(rows, gap):
    """The 4 weeks of sessions up to the start of the current or most recent
    break: what the athlete could actually do before stopping."""
    if gap.get("phase") not in ("on_break", "returning") or not gap.get("break_start") or not rows:
        return None
    end   = dt.date.fromisoformat(gap["break_start"])
    start = end - dt.timedelta(days=BASELINE_DAYS - 1)
    block = [r for r in rows if start.isoformat() <= r["date"] <= end.isoformat()]
    if not block:
        return None
    span_start = max(start, dt.date.fromisoformat(rows[0]["date"]))
    span_days  = max((end - span_start).days + 1, 7)
    return {
        "label":    f"{_fmt(span_start)}–{_fmt(end)}",
        "days":     span_days,
        "sessions": block,
        "load":     load_summary(block, span_days),
    }


def planned_vs_logged(plan_full, rows, days=ANALYSIS_DAYS, today=None):
    """Planned vs logged session counts per discipline over the last `days` (today excluded)."""
    today = today or dt.date.today()
    lo, hi = (today - dt.timedelta(days=days)).isoformat(), today.isoformat()
    tracked = ENDURANCE + ("strength_training",)
    out = {}
    for s in plan_full or []:
        if isinstance(s, dict) and s.get("discipline") in tracked and lo <= str(s.get("date", "")) < hi:
            out.setdefault(s["discipline"], {"planned": 0, "logged": 0})["planned"] += 1
    for r in rows:
        if r["discipline"] in tracked and lo <= r["date"] < hi:
            out.setdefault(r["discipline"], {"planned": 0, "logged": 0})["logged"] += 1
    return out


# ── Plan / wellness / race context ───────────────────────────────────────────
def detect_race_conflicts(plan_full, races, days_before=2, max_easy_min=45):
    """
    Deterministic sanity check (no AI judgment needed): flags any session in
    the last `days_before` days before a race that isn't rest or short/easy.
    E.g. a long bike ride the night before a marathon should never happen —
    this catches that class of bug regardless of what Claude decides.
    """
    if not plan_full or not races:
        return []
    conflicts = []
    for r in races:
        try:
            race_date = dt.date.fromisoformat(r["date"])
        except Exception:
            continue
        window_start = race_date - dt.timedelta(days=days_before)
        for s in plan_full:
            try:
                sdate = dt.date.fromisoformat(s["date"])
            except Exception:
                continue
            if not (window_start <= sdate <= race_date):  # <= includes race day itself
                continue
            if s.get("discipline") in ("rest", "race", None):
                continue
            # Skip the race's own entry on race day itself (e.g. a plan
            # session literally titled "*** RACE DAY: FULL MARATHON ***")
            # — that's the race, not a conflicting training session.
            summary_lower = (s.get("summary") or "").lower()
            if sdate == race_date and ("race day" in summary_lower or "***" in summary_lower):
                continue
            dur = s.get("duration_min") or 0
            if dur and dur <= max_easy_min:
                continue
            conflicts.append({
                "race_name": r["name"], "race_date": race_date.isoformat(),
                "session_date": s["date"], "discipline": s.get("discipline", "?"),
                "summary": s.get("summary", ""), "duration_min": dur,
                "days_before_race": (race_date - sdate).days,
            })
    conflicts.sort(key=lambda c: (c["race_date"], c["session_date"]))
    return conflicts


def summarise_plan(plan_full, weeks=4, today=None):
    """Return upcoming plan sessions for the next N weeks."""
    if not plan_full:
        return []
    today  = today or dt.date.today()
    cutoff = today + dt.timedelta(weeks=weeks)
    rows = []
    for s in plan_full:
        try:
            date = dt.date.fromisoformat(s["date"])
        except Exception:
            continue
        if date < today or date > cutoff:
            continue
        rows.append({
            "date":         s["date"],
            "day":          s.get("day"),
            "discipline":   s.get("discipline"),
            "summary":      s.get("summary"),
            "duration_min": s.get("duration_min"),
            "pace":         s.get("pace"),
            "power":        s.get("power"),
            "distance":     s.get("distance"),
            "notes":        (s.get("notes") or "")[:200],
        })
    return rows


def summarise_wellness(wellness_store, days=ANALYSIS_DAYS, today=None):
    if not wellness_store:
        return []
    cutoff = (today or dt.date.today()) - dt.timedelta(days=days)
    rows = []
    for day, vals in wellness_store.items():
        try:
            if dt.date.fromisoformat(day) < cutoff:
                continue
        except (TypeError, ValueError):
            continue
        if isinstance(vals, dict):
            rows.append({"date": day, **{k: v for k, v in vals.items() if _num(v) is not None}})
    return sorted(rows, key=lambda x: x["date"])


def races_block_text(races, today):
    """Race targets as prompt lines, soonest first."""
    race_lines = []
    for r in races:
        d = (dt.date.fromisoformat(r["date"]) - today).days
        if d < 0:
            continue
        dist = r.get("distances", {}) or {}
        dbits = []
        if dist.get("swim_m"):  dbits.append(f"swim {dist['swim_m']}m")
        if dist.get("bike_km"): dbits.append(f"bike {dist['bike_km']}km")
        if dist.get("run_km"):  dbits.append(f"run {dist['run_km']}km")
        dist_txt = (" [" + ", ".join(dbits) + "]") if dbits else ""

        tgt = r.get("targets", {}) or {}
        bits = []
        if "run_pace_sec_km" in tgt:
            s = tgt["run_pace_sec_km"]; bits.append(f"run {s//60}:{s%60:02d}/km")
        if "bike_power_w" in tgt:
            bits.append(f"bike ~{tgt['bike_power_w']}W")
        if "bike_speed_kmh" in tgt:
            bits.append(f"bike ~{tgt['bike_speed_kmh']}km/h")
        if "swim_pace_100m_sec" in tgt:
            s = tgt["swim_pace_100m_sec"]; bits.append(f"swim {s//60}:{s%60:02d}/100m")
        detail = (" — " + ", ".join(bits)) if bits else ""
        note = f" ({r['note']})" if r.get("note") else ""
        race_lines.append(f"- {r['name']}: {d} days away{dist_txt}{detail}{note}")
    return "\n".join(race_lines) if race_lines else "- No upcoming races configured"


def continuity_block(gap, planned_logged, baseline):
    """The TRAINING CONTINUITY section of the prompt, as plain facts."""
    lines = []
    if gap["phase"] == "no_history":
        lines.append("- No swim/bike/run sessions on record.")
    else:
        lines.append(f"- Last swim/bike/run: {gap['last_session']} "
                     f"({gap['days_since_last_session']} days ago)")
        lines.append("- Last session per discipline: " + ", ".join(
            f"{k} {v['date']} ({v['days_ago']}d ago)" for k, v in gap["last_by_discipline"].items()))
    lines.append("- Last sleep/body-battery data from the watch: " + (
        f"{gap['last_watch_data']} ({gap['days_since_watch_data']}d ago)"
        if gap["last_watch_data"] else "none"))
    sev = (gap.get("severity") or "").upper()
    fs  = gap.get("false_start_sessions") or 0
    if fs:
        brk_txt = (f"only {fs} swim/bike/run session{'s' if fs > 1 else ''} in the "
                   f"{gap['break_days']} days since {gap['break_start']}, treated as one break")
    else:
        brk_txt = f"{gap['break_days']} days without a swim/bike/run"
    status = {
        "active":     "ACTIVE — training normally; no break in progress or recently ended.",
        "on_break":   (f"ON BREAK — {brk_txt} ({sev} break). Rebuild length: "
                       f"{gap['rebuild_weeks']} week(s), starting from the next planned session."),
        "returning":  (f"RETURNING — back since {gap['returned_on']} after a {gap['break_days']}-day "
                       f"({sev}) break; {gap['sessions_since_return']} session(s) since. Now in "
                       f"rebuild week {gap['rebuild_week']} of {gap['rebuild_weeks']}."),
        "no_history": "NO HISTORY — no Garmin training data to assess.",
    }[gap["phase"]]
    lines.append(f"- STATUS: {status}")
    if gap.get("data_note"):
        lines.append(f"- Data check: {gap['data_note']}")
    for s in gap.get("stale_disciplines", []):
        lines.append(f"- Stale discipline: {s['discipline']} — "
                     + (f"last {s['last']} ({s['days_ago']}d ago)" if s["last"] else "never logged"))
    if planned_logged:
        lines.append(f"- Planned vs logged, last {ANALYSIS_DAYS} days: " + ", ".join(
            f"{d} {v['logged']}/{v['planned']}" for d, v in sorted(planned_logged.items())))
    if baseline:
        per = "; ".join(
            f"{d}: {t['per_week']['sessions']} sessions, {t['per_week']['minutes']} min, "
            f"{t['per_week']['km']} km per week (longest {t['longest_km']} km / {t['longest_min']} min)"
            for d, t in sorted(baseline["load"].items()))
        lines.append(f"- PRE-BREAK BASELINE ({baseline['label']}, {baseline['days']} days): "
                     f"{per or 'no swim/bike/run'}")
    return "\n".join(lines)


def gather_context(today=None):
    """Everything the prompt needs, computed from the data files."""
    today = today or dt.date.today()
    acts     = load_json(ACTIVITIES_FILE)
    wellness = load_json(WELLNESS_FILE)
    plan     = load_json(PLAN_FULL_FILE) if PLAN_FULL_FILE.exists() else []
    if isinstance(plan, dict):
        plan = list(plan.values())

    rows     = session_rows(acts, today)
    upcoming = summarise_plan(plan, weeks=4, today=today)
    gap      = detect_training_gap(rows, wellness, {s["discipline"] for s in upcoming}, today)
    baseline = prebreak_baseline(rows, gap)
    recent   = [r for r in rows if r["date"] >= (today - dt.timedelta(days=ANALYSIS_DAYS)).isoformat()]

    if gap["phase"] == "no_history":
        window = "no sessions on record"
    elif baseline:
        window = f"last {ANALYSIS_DAYS} days + pre-break baseline {baseline['label']}"
    else:
        window = f"last {ANALYSIS_DAYS} days"

    # Notes written during a break explain it (illness, injury, travel), so
    # reach back to the start of the break, not just the last 14 days.
    notes_days = ANALYSIS_DAYS
    if gap.get("break_start"):
        since_break = (today - dt.date.fromisoformat(gap["break_start"])).days
        notes_days = min(120, max(ANALYSIS_DAYS, since_break + 7))
    notes = load_athlete_notes(days=notes_days, today=today)

    races     = load_races()
    conflicts = detect_race_conflicts(plan, races, days_before=2)
    return {
        "today":          today,
        "gap":            gap,
        "baseline":       baseline,
        "recent":         recent,
        "window":         window,
        "upcoming":       upcoming,
        "wellness":       summarise_wellness(wellness, days=ANALYSIS_DAYS, today=today),
        "planned_logged": planned_vs_logged(plan, rows, ANALYSIS_DAYS, today),
        "notes":          notes,
        "notes_days":     notes_days,
        "races":          races,
        "conflicts":      conflicts,
    }


def build_prompt(ctx):
    today     = ctx["today"]
    gap       = ctx["gap"]
    baseline  = ctx["baseline"]
    conflicts = ctx["conflicts"]

    if ctx["notes"]:
        notes_block = "\n".join(f"- {n['date']}: {n['text']}" for n in ctx["notes"])
    else:
        notes_block = "None reported."

    # Deterministic pre-race conflict detection (e.g. a long ride the night
    # before a marathon) — these are non-negotiable fixes, not suggestions
    # that depend on Claude's judgment.
    if conflicts:
        conflict_lines = "\n".join(
            f"- {c['session_date']} [{c['discipline']}] \"{c['summary']}\" "
            f"({c['duration_min']}min) is only {c['days_before_race']} day(s) "
            f"before {c['race_name']} on {c['race_date']}"
            for c in conflicts
        )
        conflicts_block = (
            "The following sessions are dangerously close to a race and are "
            "NOT rest/easy — these MUST be addressed in proposed_changes "
            "(convert to rest or a short shakeout), regardless of the normal "
            "4/8-week change window:\n" + conflict_lines
        )
    else:
        conflicts_block = "None detected."

    baseline_section = ""
    if baseline:
        baseline_section = (f"\nPRE-BREAK SESSIONS ({baseline['label']} — what I could do before the break):\n"
                            f"{json.dumps(baseline['sessions'], indent=1)}\n")

    return f"""
Today is {today.isoformat()}. Review my training against my plan.

TRAINING CONTINUITY (computed from my Garmin data; treat as fact):
{continuity_block(gap, ctx['planned_logged'], baseline)}

RECENT SESSIONS (last {ANALYSIS_DAYS} days):
{json.dumps(ctx['recent'], indent=1) if ctx['recent'] else "None logged."}
{baseline_section}
WELLNESS (sleep minutes & body battery, last {ANALYSIS_DAYS} days):
{json.dumps(ctx['wellness'], indent=1)}

UPCOMING PLAN (next 4 weeks):
{json.dumps(ctx['upcoming'], indent=1)}

RACE TARGETS (in date order — prioritise the nearest):
{races_block_text(ctx['races'], today)}

ATHLETE-REPORTED CONTEXT (last {ctx['notes_days']} days — self-reported, not visible in Garmin data):
{notes_block}

PRE-RACE SCHEDULING CONFLICTS (auto-detected, non-negotiable):
{conflicts_block}

Respond with ONLY this JSON structure (no extra text):
{{
  "summary": "<2-4 sentences — see the summary rule below>",
  "suggestions": [
    "<suggestion 1 — max 2 sentences, specific and actionable>",
    "<suggestion 2>",
    "<suggestion 3>",
    "<suggestion 4 — optional>",
    "<suggestion 5 — optional>"
  ],
  "proposed_changes": [
    {{
      "date": "YYYY-MM-DD",
      "discipline": "running|cycling|swimming|strength_training|rest",
      "current_session": "<brief description of what the plan currently says>",
      "proposed_session": "<short title + key targets, max 80 chars, e.g. 'Easy run 30 min Z2 (rebuild wk 1)'>",
      "proposed_duration_min": <new length in whole minutes, or null when skipping or unchanged>,
      "change_type": "increase|decrease|replace|skip|add",
      "reason": "<1 sentence why>"
    }}
  ]
}}

Rules:
- TRAINING CONTINUITY decides what kind of review this is:
    * ACTIVE: normal weekly review of recent sessions against the plan.
    * ON BREAK or RETURNING: rebuild the coming weeks as a progressive return to
      training (rules below). proposed_changes must not be empty, and never
      describe training as on track.
    * NO HISTORY: athlete notes are the only signal. If they mention illness,
      injury, travel or returning to training, adjust the next 7 days (intensity
      to easy, sessions that clash with stated unavailability to rest). Otherwise
      make no changes and say there is no Garmin history to assess.
- Return-to-training rebuild:
    * Size it from the PRE-BREAK BASELINE (what I actually did), never from the
      plan's current progression — the plan kept advancing while I didn't train.
    * ON BREAK: assume I restart with the next planned session and rebuild over the
      "Rebuild length" weeks. RETURNING: continue from the current rebuild week;
      don't restart it.
    * SHORT break (7-13 days): first 3-4 days easy (Z1-Z2, no intervals), week 1 at
      ~80% of baseline weekly volume, then back to the plan.
    * MODERATE break (14-27 days): week 1 ~60-70% of baseline volume, week 2
      ~80-90%; intensity only from week 2.
    * EXTENDED break (28+ days): week 1 ~50% of baseline volume, then +10-15% per
      week; no intervals or race-pace work in the first 2 weeks; the first long
      run/ride at most ~50% of the baseline's longest.
    * If a discipline's baseline is very low (under ~2 sessions a week), a
      percentage of it is meaningless: start that discipline at 2-3 short, easy
      sessions a week (e.g. 20-30 min runs, run/walk if needed) and build from there.
    * Running ramps slowest (tendons and bones de-condition faster than heart and
      lungs); swimming and cycling can come back faster.
    * Never prescribe more than the original plan session, and never add
      "make-up" sessions for missed ones.
    * Keep my training days. Use "replace" with proposed_duration_min for a
      shorter/easier version, or "skip" to turn a session into rest.
    * A stale discipline gets its own rebuild under these rules, even when the
      others are ACTIVE.
    * Use ATHLETE-REPORTED CONTEXT to explain the break. After illness with fever,
      chest symptoms or a doctor's restriction, go more conservative than the
      above; after an injury, keep the affected discipline lowest. If a note gives
      a restart date, sessions before it become rest.
    * If the Data check says nothing at all has synced, still plan as if it was a
      real break (a cautious plan is the safer mistake) and say in the summary
      that if I have been training, my Garmin sync needs fixing.
    * Up to 30 proposed_changes are allowed for a rebuild: cover every session of
      the rebuild period, nearest first.
- Summary rule: ON BREAK / RETURNING — first sentence states the break (days since
  the last session and its date) and the Data check verdict; then how the rebuild
  works; then, if the nearest race is within 16 weeks, say plainly whether its
  target still looks realistic and what you'd change. ACTIVE — a normal 2-3
  sentence assessment of the last {ANALYSIS_DAYS} days.
- ATHLETE-REPORTED CONTEXT overrides normal training-load heuristics. If it
  mentions illness, injury, or exhaustion, prioritise reducing load/intensity
  over the next 3-7 days even if the Garmin data alone wouldn't suggest it —
  self-reported symptoms are information the wearable can't see. If it
  mentions travel, look at sessions falling within that date range and
  propose realistic adjustments (e.g. shorter sessions, bodyweight strength
  instead of gym, flag long rides that need a bike you won't have access to).
  Reference the specific note in your "reason" field when a change is driven
  by it, so it's clear where the suggestion came from.
- If PRE-RACE SCHEDULING CONFLICTS lists any items, those changes are MANDATORY
  and must be included in proposed_changes even if it pushes you over the
  usual limit — athlete safety before a race takes priority.
- Every proposed_change that addresses a PRE-RACE SCHEDULING CONFLICT MUST use
  change_type "skip" — never "replace" or "decrease" for these. A session flagged
  as a conflict is being removed entirely (converted to rest), not modified into
  a smaller version of itself. Use "replace"/"decrease" only for ordinary
  performance-based suggestions unrelated to a detected conflict.
- ACTIVE: only propose changes where you see clear evidence (e.g. 2+ missed
  sessions, consistent HR too high, pace trend worsening, a stale discipline, or
  an explicit athlete note), and keep proposed_changes to max 6 entries —
  quality over quantity.
- proposed_changes may be empty [] ONLY if STATUS is ACTIVE, training is genuinely
  on track, no discipline is stale, AND no athlete notes signal illness, injury,
  travel, or return to training.
- Suggestions should prioritise the nearest race target.
- Race awareness: if a race in RACE TARGETS above is NOT reflected in the current
  plan structure (e.g. it was added after the plan was built), you may propose
  changes to sessions further out than the usual 4-week window specifically to
  prepare for it — the further out the race, the more gradual the adjustment
  should be:
    * Race 0-3 weeks away: propose a short taper/race-specific prep block in the
      days leading into it (reduced volume, race-pace touches, extra rest).
    * Race 4-8 weeks away: you may propose a gradual build across the intervening
      weeks (e.g. progressively increasing race-discipline volume or race-pace
      work), still within the change limits above.
    * Race 8+ weeks away: only mention it in "summary" as something to plan for
      later — don't propose concrete session changes yet, there's no urgency.
- Do not change sessions in the week of ANY race unless that race is the one
  being prepared for.
- Don't invent new distances beyond what's realistic from current fitness — the
  goal is arriving fresh and injury-free, not peak performance for an unplanned
  race squeezed into an existing block.
"""


# ── Claude API call ───────────────────────────────────────────────────────────
def call_claude(prompt: str, api_key: str) -> dict:
    payload = json.dumps({
        "model": MODEL,
        "max_tokens": MAX_TOKENS,
        "system": (
            "You are an expert triathlon coach helping an amateur athlete. "
            "Their upcoming races and targets are given in the user message — "
            "prioritise the nearest race when giving advice. "
            "The athlete trains from Malta. Respond ONLY with valid JSON matching the "
            "schema provided — no preamble, no markdown fences."
        ),
        "messages": [{"role": "user", "content": prompt}],
    }).encode()

    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=payload,
        headers={
            "Content-Type":      "application/json",
            "x-api-key":         api_key,
            "anthropic-version": "2023-06-01",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            body = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        # The response body says WHY (no credits, bad key, overloaded...);
        # str(e) on its own is just "HTTP Error 400: Bad Request".
        detail = ""
        try:
            err = json.loads(e.read().decode("utf-8", "replace")).get("error", {})
            detail = f" ({err.get('type', 'error')}): {err.get('message', '')}".rstrip(": ")
        except Exception:
            pass
        raise RuntimeError(f"Anthropic API HTTP {e.code}{detail}") from None

    if body.get("stop_reason") == "max_tokens":
        raise RuntimeError(f"Claude's reply was cut off at max_tokens={MAX_TOKENS}, so the JSON is incomplete")
    text = "".join(b.get("text", "") for b in body.get("content", [])
                   if b.get("type") == "text").strip()
    # Strip markdown fences if Claude adds them anyway
    if text.startswith("```"):
        text = text.split("\n", 1)[1].rsplit("```", 1)[0].strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"Claude's reply wasn't valid JSON ({e.msg} at char {e.pos})") from None


def error_hint(err):
    """Plain-language next step for a failed analysis (shown on the dashboard)."""
    e = (err or "").lower()
    m = re.search(r"\bhttp(?: error)? (\d{3})", e)
    code = int(m.group(1)) if m else None
    if "not set" in e:
        return "Add ANTHROPIC_API_KEY under GitHub → Settings → Secrets and variables → Actions."
    if "credit balance" in e:
        return ("The API organization that owns this key is out of credits. Buy API credits at "
                "platform.claude.com/settings/billing in that same organization (claude.ai plan "
                "credits don't count), then tap Run AI Analysis Now.")
    if "limit" in e and ("usage" in e or "spend" in e):
        return ("The API spend limit has been reached. Raise it at platform.claude.com "
                "(Limits), then tap Run AI Analysis Now.")
    if code == 401 or "x-api-key" in e or "authentication_error" in e:
        return ("The ANTHROPIC_API_KEY secret is invalid or revoked. Create a new key at "
                "platform.claude.com and update the GitHub secret.")
    if code == 429:
        return "Rate-limited by the Anthropic API. Retry in a few minutes."
    if code in (500, 502, 503, 529) or "overloaded" in e:
        return "The Anthropic API was temporarily unavailable. Retry in a few minutes."
    if "max_tokens" in e:
        return "Claude's reply was cut off. Retry; if it keeps happening, raise MAX_TOKENS in ai_coaching.py."
    if "valid json" in e:
        return "Claude's reply wasn't valid JSON. Retry."
    if code == 400 and "bad request" in e:
        return ("The API refused the request, but this run didn't record why. The next run will "
                "show the reason. The usual causes are no credits or a spend limit.")
    if code == 400:
        return "The API refused the request: the reason is in the message above."
    if "timed out" in e:
        return "The API took too long to answer. Retry."
    return "Tap Run AI Analysis Now to retry."


# ── Return-from-break trigger (sync.yml) ─────────────────────────────────────
def check_return():
    """Set RETURN_FROM_BREAK=true in $GITHUB_ENV when the athlete has just come
    back from a break and no analysis has run since, so the plan is rebuilt
    right away instead of waiting for Saturday. Never fails the sync."""
    flag, reason = False, ""
    try:
        today = dt.date.today()
        rows  = session_rows(load_json(ACTIVITIES_FILE), today)
        gap   = detect_training_gap(rows, load_json(WELLNESS_FILE), None, today)
        if gap["phase"] == "returning":
            prev = load_json(COACHING_FILE)
            seen = ((prev.get("gap") or {}).get("last_session")
                    or (prev.get("generated_at") or "")[:10])
            flag = not seen or seen < gap["returned_on"]
            reason = (f"back after a {gap['break_days']}-day break; last analysis saw "
                      f"sessions up to {seen or 'nothing'}")
        else:
            reason = f"phase {gap['phase']}"
    except Exception as e:
        reason = f"check failed: {e}"
    env_file = os.environ.get("GITHUB_ENV")
    if env_file:
        with open(env_file, "a") as f:
            f.write(f"RETURN_FROM_BREAK={'true' if flag else 'false'}\n")
    print(f"Return-from-break check: {'re-plan now' if flag else 'no'} ({reason})")


# ── Main ──────────────────────────────────────────────────────────────────────
def main():
    if "--check-return" in sys.argv[1:]:
        check_return()
        return

    ctx = gather_context()
    gap = ctx["gap"]
    print(f"Training continuity: {gap['phase']}"
          + (f" ({gap['days_since_last_session']} days since last swim/bike/run)"
             if gap.get("days_since_last_session") is not None else ""))

    api_key = os.environ.get("ANTHROPIC_API_KEY", "")
    error, result = None, {}
    if not api_key:
        error = "ANTHROPIC_API_KEY is not set"
    else:
        print("Calling Claude API for coaching analysis...")
        try:
            result = call_claude(build_prompt(ctx), api_key)
            if not isinstance(result, dict) or not str(result.get("summary") or "").strip():
                raise RuntimeError("Claude's reply had no summary")
        except Exception as e:
            error = str(e) or type(e).__name__

    if error:
        print(f"Claude API call failed: {error}")
        print(f"::warning title=AI coaching failed::{error}")
        # No plan changes on failure, but keep the failure and the (AI-free)
        # training-gap facts visible on the dashboard.
        result = {"summary": "", "suggestions": [], "proposed_changes": [],
                  "error": error, "error_hint": error_hint(error)}

    result["suggestions"] = [s for s in (result.get("suggestions") or []) if isinstance(s, str) and s.strip()]
    changes = []
    for c in result.get("proposed_changes") or []:
        if not isinstance(c, dict):
            continue
        dur = _num(c.get("proposed_duration_min"))
        c["proposed_duration_min"] = int(round(dur)) if dur and 0 < dur <= 600 else None
        changes.append(c)
    result["proposed_changes"] = changes

    # Safety net: even if Claude ignored the "skip" instruction above, force
    # any proposed_change that actually addresses a detected conflict to say
    # "skip" — the label shown to the user should always match what
    # apply_coaching.py will actually do (which already forces rest/30min
    # for conflict fixes regardless of the AI's stated change_type).
    conflict_keys = {(c["session_date"], c["discipline"]) for c in ctx["conflicts"]}
    for change in changes:
        key = (change.get("date"), change.get("discipline"))
        if key in conflict_keys and change.get("change_type") != "skip":
            print(f"  Normalizing change_type for {key}: "
                  f"'{change.get('change_type')}' -> 'skip' (matches a detected conflict)")
            change["change_type"] = "skip"

    result.pop("weeks_analysed", None)
    result.update({
        "generated_at":    dt.datetime.now(dt.timezone.utc).isoformat(),
        "analysis_window": ctx["window"],
        "gap":             gap,
        "model":           MODEL,
    })
    COACHING_FILE.write_text(json.dumps(result, indent=2))
    # Counts only: the repo is public, so its Actions logs are too.
    print(f"Coaching saved → {COACHING_FILE}")
    print(f"Suggestions: {len(result['suggestions'])}  |  Proposed changes: {len(changes)}")


if __name__ == "__main__":
    main()
