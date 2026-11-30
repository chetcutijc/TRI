"""
scripts/apply_coaching.py
Merges the AI coaching proposed_changes (data/ai_coaching.json) into the
master training plan (data/plan_full.json) and optionally writes an ICS
(docs/ai_coaching_adjustments.ics) of only the modified sessions.

Called by:
  - .github/workflows/apply_coaching.yml  (manual "Apply to Dashboard" button)
  - .github/workflows/coach_note.yml      (auto-triggered after a coach note)

Reads:    data/ai_coaching.json, data/plan_full.json
Writes:   data/plan_full.json (in-place), docs/ai_coaching_adjustments.ics
"""

import json
import re
import datetime as dt
from pathlib import Path

COACHING_FILE      = Path("data/ai_coaching.json")
PLAN_FILE          = Path("data/plan_full.json")
ATHLETE_NOTES_FILE = Path("data/athlete_notes.json")
ICS_OUT        = Path("docs/ai_coaching_adjustments.ics")

# How far out the AI is allowed to auto-apply changes (days).
# The plan has 2-week change windows; set a generous cap so that
# illness/return-to-training notes (which may need next-day changes) work.
MAX_DAYS_AHEAD = 56   # 8 weeks


# ── ICS helpers ───────────────────────────────────────────────────────────────
def _ics_fold(line, limit=73):
    if len(line) <= limit:
        return line
    out = [line[:limit]]
    rest = line[limit:]
    while len(rest) > limit - 1:
        out.append(" " + rest[:limit - 1])
        rest = rest[limit - 1:]
    if rest:
        out.append(" " + rest)
    return "\r\n".join(out)


def _ics_esc(s):
    return (s or "").replace("\\", "\\\\").replace(";", "\\;") \
                    .replace(",", "\\,").replace("\n", "\\n")


def _vevent(uid, date_str, summary, description, hour_start=8, hour_end=9):
    date = dt.date.fromisoformat(date_str)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    t_start = f"{hour_start:02d}0000"
    t_end   = f"{hour_end:02d}0000"
    return "\r\n".join([
        "BEGIN:VEVENT",
        _ics_fold(f"UID:{uid}@jean-coaching"),
        f"DTSTAMP:{stamp}",
        f"DTSTART:{date.strftime('%Y%m%d')}T{t_start}",
        f"DTEND:{date.strftime('%Y%m%d')}T{t_end}",
        _ics_fold(f"SUMMARY:{_ics_esc(summary)}"),
        _ics_fold(f"DESCRIPTION:{_ics_esc(description)}"),
        "END:VEVENT",
    ])


def write_ics(changes_applied):
    """Write a minimal ICS containing only the sessions that were changed."""
    if not changes_applied:
        ICS_OUT.unlink(missing_ok=True)
        return
    events = []
    for c in changes_applied:
        summary = f"[AI Adjusted] {c['proposed_session'][:60]}"
        desc = (
            f"AI coaching adjustment ({c['change_type']})\n"
            f"Original: {c.get('current_session', 'unknown')}\n"
            f"Proposed: {c['proposed_session']}\n"
            f"Reason: {c.get('reason', '')}"
        )
        events.append(_vevent(
            uid=f"coaching-{c['date']}-{c['discipline']}",
            date_str=c["date"],
            summary=summary,
            description=desc,
        ))
    lines = [
        "BEGIN:VCALENDAR", "VERSION:2.0",
        "PRODID:-//Jean AI Coaching//EN", "CALSCALE:GREGORIAN",
    ] + events + ["END:VCALENDAR"]
    ICS_OUT.parent.mkdir(parents=True, exist_ok=True)
    ICS_OUT.write_text("\r\n".join(lines), encoding="utf-8")
    print(f"ICS written → {ICS_OUT}  ({len(events)} events)")


# ── Deterministic note-driven overrides ───────────────────────────────────────
# Applied BEFORE AI proposed_changes, so the AI can still refine further.
# These handle clear, unambiguous notes (holidays, travel windows) that the AI
# may miss when there is no Garmin data to anchor its analysis.

def _load_recent_notes(days=30):
    if not ATHLETE_NOTES_FILE.exists():
        return []
    try:
        notes = json.loads(ATHLETE_NOTES_FILE.read_text()).get("notes", [])
    except Exception:
        return []
    cutoff = (dt.date.today() - dt.timedelta(days=days)).isoformat()
    return [n for n in notes if n.get("date", "") >= cutoff]


def _parse_holiday_dates(notes):
    """
    Look for 'public holiday' / 'no swimming' / 'no swim' patterns in notes
    and extract the referenced dates.  Returns a set of ISO date strings.

    Handles multiple date formats Jean uses:
      - "Dec 8"   (Month Day)
      - "8 Dec"   (Day Month)
      - "Dec-8"   (Month-hyphen-Day)
      - "8-Dec"   (Day-hyphen-Month)
    """
    holiday_dates = set()
    months = {'jan':1,'feb':2,'mar':3,'apr':4,'may':5,'jun':6,
              'jul':7,'aug':8,'sep':9,'oct':10,'nov':11,'dec':12}
    mon_pat = (r'Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|'
               r'Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|'
               r'Nov(?:ember)?|Dec(?:ember)?')
    # Month-first: "Dec 8" or "Dec-8"
    re_mf = re.compile(rf'\b({mon_pat})[\s\-](\d{{1,2}})(?:[\s\-](\d{{4}}))?\b', re.IGNORECASE)
    # Day-first: "8 Dec" or "8-Dec"
    re_df = re.compile(rf'\b(\d{{1,2}})[\s\-]({mon_pat})(?:[\s\-](\d{{4}}))?\b', re.IGNORECASE)

    def _extract_dates(text):
        found = set()
        for m in re_mf.finditer(text):
            mon = months.get(m.group(1).lower()[:3])
            day = int(m.group(2))
            year = int(m.group(3)) if m.group(3) else dt.date.today().year
            if mon:
                try: found.add(dt.date(year, mon, day).isoformat())
                except ValueError: pass
        for m in re_df.finditer(text):
            day = int(m.group(1))
            mon = months.get(m.group(2).lower()[:3])
            year = int(m.group(3)) if m.group(3) else dt.date.today().year
            if mon:
                try: found.add(dt.date(year, mon, day).isoformat())
                except ValueError: pass
        return found

    for note in notes:
        text = note.get("text", "").lower()
        if not any(kw in text for kw in ('holiday', 'no swim', 'no swimming',
                                          'pool closed', 'swim cancelled')):
            continue
        holiday_dates |= _extract_dates(note.get("text", ""))
    return holiday_dates


def _parse_return_window(notes):
    """
    Look for 'start easy from <date>' / 'return' / 'back from <date>' patterns.
    Returns (start_date, end_date) or None.  Default easy window = 7 days.

    Handles date formats Jean uses:
      - "Nov-30"  (Month-hyphen-Day)
      - "Nov 30"  (Month Day)
      - "30 Nov"  (Day Month)
      - "2026-11-30" (ISO)
    Also handles optional day-of-week prefix: "Monday Nov-30"
    """
    months = {'jan':1,'feb':2,'mar':3,'apr':4,'may':5,'jun':6,
              'jul':7,'aug':8,'sep':9,'oct':10,'nov':11,'dec':12}
    mon_pat = (r'Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|'
               r'Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|'
               r'Nov(?:ember)?|Dec(?:ember)?')
    dow_pat = r'(?:Mon(?:day)?|Tue(?:sday)?|Wed(?:nesday)?|Thu(?:rsday)?|Fri(?:day)?|Sat(?:urday)?|Sun(?:day)?)'
    trigger = r'(?:start easy from|start easy|easy from|return to training from|back from|returning from)'

    # Three sub-patterns for the date part:
    #   a) ISO: 2026-11-30
    #   b) Month-first: Nov-30 | Nov 30 | November 30
    #   c) Day-first: 30 Nov | 30-Nov | 30 November
    date_re = re.compile(
        rf'{trigger}\s+(?:{dow_pat}\s+)?'
        rf'(?:(\d{{4}}-\d{{2}}-\d{{2}})'          # group 1: ISO
        rf'|({mon_pat})[\s\-](\d{{1,2}})(?:[\s\-](\d{{4}}))?'  # groups 2,3,4: Month-first
        rf'|(\d{{1,2}})[\s\-]({mon_pat})(?:[\s\-](\d{{4}}))?)',  # groups 5,6,7: Day-first
        re.IGNORECASE)

    def _resolve(m):
        if m.group(1):
            return dt.date.fromisoformat(m.group(1))
        elif m.group(2):
            mon = months.get(m.group(2).lower()[:3])
            day = int(m.group(3))
            year = int(m.group(4)) if m.group(4) else dt.date.today().year
            return dt.date(year, mon, day)
        elif m.group(5):
            day = int(m.group(5))
            mon = months.get(m.group(6).lower()[:3])
            year = int(m.group(7)) if m.group(7) else dt.date.today().year
            return dt.date(year, mon, day)
        raise ValueError("no date group matched")

    for note in sorted(notes, key=lambda n: n.get("date",""), reverse=True):
        text = note.get("text","")
        m = date_re.search(text)
        if not m:
            continue
        try:
            start = _resolve(m)
        except (ValueError, AttributeError):
            continue
        return start, start + dt.timedelta(days=6)
    return None


def apply_note_overrides(plan: list, coach_changed=frozenset()) -> list:
    """
    Deterministically patch plan_full based on recent athlete notes:
      1. Remove swim sessions on stated public holidays.
      2. Downgrade intensity sessions in the stated return-to-training window,
         except sessions the AI coach re-planned in this run (it read the same
         notes; `coach_changed` holds their id()s) or that are already eased.
    Returns the patched plan and a list of change dicts for the ICS.
    """
    notes   = _load_recent_notes()
    changes = []
    today   = dt.date.today()

    # 1. Holiday swim removals
    holiday_dates = _parse_holiday_dates(notes)
    for date_str in holiday_dates:
        try:
            hdate = dt.date.fromisoformat(date_str)
        except ValueError:
            continue
        if hdate < today:
            continue
        for s in plan:
            if s.get("date") == date_str and s.get("discipline") == "swimming":
                original = s.get("summary","")
                s["discipline"]   = "rest"
                s["summary"]      = "[Holiday] Swim cancelled — pool closed"
                s["duration_min"] = 0
                _set_coach_note(s, f"[Note-driven] Pool closed on this date per athlete note.\nOriginal: {original}")
                s["pace"] = s["power"] = s["distance"] = None
                changes.append({
                    "date": date_str, "discipline": "swimming",
                    "current_session": original,
                    "proposed_session": "Rest — pool closed (public holiday)",
                    "change_type": "skip",
                    "reason": "Athlete note: public holiday, no swimming."
                })
                print(f"  HOLIDAY  {date_str} swimming → rest")

    # 2. Return-to-training easy window
    window = _parse_return_window(notes)
    if window:
        w_start, w_end = window
        intensity_keywords = ('tempo', 'interval', 'threshold', 'z4', 'z5',
                               '210', '245', 'vo2', 'race pace', '5:35', '5:20',
                               '4:55', 'long ride', 'long run')
        for s in plan:
            try:
                sdate = dt.date.fromisoformat(s.get("date",""))
            except ValueError:
                continue
            if not (w_start <= sdate <= w_end):
                continue
            if s.get("discipline") in ("rest", "swimming"):
                continue
            # Leave it if the AI coach just re-planned it, or it's already eased:
            # re-wrapping it on every run is what stacked notes on these sessions.
            if id(s) in coach_changed or str(s.get("notes") or "").startswith("[Note-driven — return to training]"):
                continue
            notes_lower = ((s.get("notes") or "") + " " + (s.get("summary") or "")).lower()
            if not any(kw in notes_lower for kw in intensity_keywords):
                continue
            original_summary = s.get("summary","")
            s["summary"] = f"[AI ↓] Easy return — {s.get('discipline','session')}"
            _set_coach_note(s, (
                f"[Note-driven — return to training]\n"
                f"Keep this session very easy. No intensity this week.\n"
                f"Discipline: {s.get('discipline')} — Z1/Z2 only, 30-40 min max."
            ))
            if (s.get("duration_min") or 0) > 40:   # match the note, not the original 2-3 h session
                s["duration_min"] = 40
                s["distance"] = None
            changes.append({
                "date": s["date"], "discipline": s.get("discipline",""),
                "current_session": original_summary,
                "proposed_session": "Easy return session — Z1/Z2 only, 30-40 min",
                "change_type": "decrease",
                "reason": f"Athlete note: returning to training from {w_start.isoformat()}."
            })
            print(f"  EASY     {s['date']} {s.get('discipline')} → easy return")

    return plan, changes


# ── Coach notes: one per session, the newest ─────────────────────────────────
# Every note the AI coach or a note-driven rule writes starts with one of these
# headers. Older versions put each new note in front of the previous ones, so a
# session re-planned three times showed three notes. A new note now replaces the
# old one, and tidy_notes() collapses notes stacked by the older code.
NOTE_HEADER = re.compile(r"^\[(?:AI coaching|Note-driven)\b[^\]\n]*\]")
TITLE_TAG   = re.compile(r"^\s*\[(?:AI\b[^\]\n]*|Holiday)\]\s*")
LOAD_TAGS   = {"reduced load": "[AI ↓]", "increased load": "[AI ↑]", "added": "[AI added]"}


def split_latest_note(notes):
    """(newest coach note, everything older), or (None, notes) when the notes
    don't start with a coach note."""
    text = str(notes or "").strip()
    if not NOTE_HEADER.match(text):
        return None, text
    note, _, older = text.partition("\n\n")
    older = older.strip()
    if older.startswith("Original plan:"):      # return-to-training notes wrapped the old text
        older = older[len("Original plan:"):].strip()
    return note.strip(), older


def plan_text(notes):
    """The planner's own notes, with every coach note peeled off the front."""
    text = str(notes or "").strip()
    while True:
        note, older = split_latest_note(text)
        if note is None:
            return text
        text = older


def _base_title(summary):
    """A session title without its [AI …] / [Holiday] tags."""
    title = str(summary or "")
    while True:
        m = TITLE_TAG.match(title)
        if not m:
            return title.strip()
        title = title[m.end():]


def _set_coach_note(s, note):
    """Make `note` the session's only note. The first time a session is
    adjusted, the planner's original notes are kept (not shown) in original_notes."""
    if "original_notes" not in s:
        original = plan_text(s.get("notes"))
        if original:
            s["original_notes"] = original
    s["notes"] = note


def tidy_notes(plan):
    """Keep only each session's newest coach note, and title an AI-adjusted
    session from that note (stacked titles read e.g. "[AI ↓] [AI] Easy swim
    35 min" after a later change to 30 min). Safe to run repeatedly; returns
    how many sessions changed."""
    sessions = plan.values() if isinstance(plan, dict) else (plan or [])
    changed = 0
    for s in sessions:
        if not isinstance(s, dict):
            continue
        latest, older = split_latest_note(s.get("notes"))
        if latest is None:
            continue
        before = (s.get("notes"), s.get("summary"), s.get("original_notes"))
        if older or s.get("notes") != latest:
            _set_coach_note(s, latest)
        m = re.match(r"\[AI coaching — ([^\]\n]+)\]\nProposed: *(.+)", latest)
        if m and m.group(2).strip():
            s["summary"] = f"{LOAD_TAGS.get(m.group(1).strip(), '[AI]')} {m.group(2).strip()[:80]}"
        if (s.get("notes"), s.get("summary"), s.get("original_notes")) != before:
            changed += 1
    return changed


# ── Plan mutation ─────────────────────────────────────────────────────────────
def apply_change(session: dict, change: dict) -> dict:
    """
    Return a modified copy of *session* according to *change*.
    The original session dict is not mutated. The new note replaces any earlier
    coach note and the title comes from the proposal, so a session that is
    re-planned several times only ever shows its latest version.
    """
    s = dict(session)
    ct = change.get("change_type", "replace")
    proposed = str(change.get("proposed_session") or "").strip()
    reason = change.get("reason", "")

    if ct == "skip":
        s["discipline"]   = "rest"
        s["summary"]      = "[AI coaching: session skipped — see reason below]"
        s["duration_min"] = 0
        _set_coach_note(s, f"[AI coaching skip] Reason: {reason}\n"
                           f"Original: {change.get('current_session', '')}")
        s["pace"]         = None
        s["power"]        = None
        s["distance"]     = None

    else:   # decrease / increase / replace / generic
        label = {"decrease": "reduced load", "increase": "increased load"}.get(ct, ct)
        s["summary"] = f"{LOAD_TAGS.get(label, '[AI]')} {(proposed or _base_title(s.get('summary')))[:80]}".strip()
        _set_coach_note(s, f"[AI coaching — {label}]\nProposed: {proposed}\nReason: {reason}")

    # Return-to-training rebuilds give the new session length. Without this the
    # plan (and the Today card) would still show e.g. the original 180-min long run.
    new_dur = change.get("proposed_duration_min")
    if (ct in ("replace", "decrease", "increase")
            and isinstance(new_dur, (int, float)) and not isinstance(new_dur, bool)
            and 0 < new_dur <= 600):
        s["duration_min"] = int(round(new_dur))
        s["distance"] = None            # the old distance belonged to the old session
        if ct == "replace":
            s["pace"] = s["power"] = None   # targets now live in the proposed text

    return s


def main():
    if not COACHING_FILE.exists():
        print(f"No coaching file at {COACHING_FILE} — nothing to apply.")
        return
    if not PLAN_FILE.exists():
        print(f"Plan file missing at {PLAN_FILE} — aborting.")
        return

    coaching = json.loads(COACHING_FILE.read_text())
    proposed = coaching.get("proposed_changes", [])

    plan: list = json.loads(PLAN_FILE.read_text())
    if isinstance(plan, dict):
        plan = list(plan.values())

    # Notes stacked by older versions of this script -> the newest note only.
    tidied = tidy_notes(plan)
    if tidied:
        print(f"Tidied stacked coach notes on {tidied} session(s)")
    coach_changed = set()   # id()s of sessions the AI coach changes in this run

    today    = dt.date.today()
    cutoff   = today + dt.timedelta(days=MAX_DAYS_AHEAD)

    # Build lookup: (date_str, discipline) → list[index]
    # (a date can have multiple sessions of the same discipline — unlikely, but handle it)
    idx_map: dict[tuple, list[int]] = {}
    for i, s in enumerate(plan):
        key = (s.get("date"), s.get("discipline"))
        idx_map.setdefault(key, []).append(i)

    applied = []
    skipped = []

    for change in proposed:
        date_str   = change.get("date", "")
        discipline = change.get("discipline", "")
        ct         = change.get("change_type", "replace")

        # Guard: only apply changes within the allowed window
        try:
            change_date = dt.date.fromisoformat(date_str)
        except ValueError:
            print(f"  SKIP (bad date): {date_str}")
            skipped.append(change)
            continue

        if change_date < today:
            print(f"  SKIP (past): {date_str} {discipline}")
            skipped.append(change)
            continue
        if change_date > cutoff:
            print(f"  SKIP (too far out): {date_str} {discipline}")
            skipped.append(change)
            continue

        if ct == "add":
            # Insert a new session on that date (once: applying the same
            # coaching file again must not add it a second time)
            title = f"[AI added] {change.get('proposed_session', '')[:80]}"
            if any(s.get("date") == date_str and s.get("discipline") == discipline
                   and s.get("summary") == title for s in plan):
                print(f"  SKIP (already added): {date_str} {discipline}")
                continue
            new_session = {
                "date":         date_str,
                "day":          change_date.strftime("%A"),
                "discipline":   discipline,
                "summary":      f"[AI added] {change.get('proposed_session', '')[:80]}",
                "duration_min": None,
                "notes":        (
                    f"[AI coaching — added]\n"
                    f"Proposed: {change.get('proposed_session', '')}\n"
                    f"Reason: {change.get('reason', '')}"
                ),
                "pace": None, "power": None, "distance": None,
            }
            # Insert after the last session on the same date, or at end
            last_same_date = max(
                (i for i, s in enumerate(plan) if s.get("date") == date_str),
                default=len(plan) - 1
            )
            plan.insert(last_same_date + 1, new_session)
            coach_changed.add(id(new_session))
            # Rebuild index after insertion
            idx_map = {}
            for i, s in enumerate(plan):
                key = (s.get("date"), s.get("discipline"))
                idx_map.setdefault(key, []).append(i)
            applied.append(change)
            print(f"  ADD  {date_str} {discipline}: {change.get('proposed_session','')[:60]}")
            continue

        # For skip/replace/increase/decrease — find the matching session
        key     = (date_str, discipline)
        indices = idx_map.get(key, [])

        if not indices:
            # Try rest discipline as fallback for skip
            if ct == "skip":
                rest_key = (date_str, "rest")
                indices  = idx_map.get(rest_key, [])
            if not indices:
                print(f"  SKIP (no match): {date_str} {discipline}")
                skipped.append(change)
                continue

        # Apply to the first matching session (there's almost never more than one)
        i = indices[0]
        plan[i] = apply_change(plan[i], change)
        coach_changed.add(id(plan[i]))
        applied.append(change)
        print(f"  {ct.upper():8s} {date_str} {discipline}: {change.get('proposed_session','')[:60]}")

    # Apply deterministic note-driven overrides first (holidays, easy windows).
    # This runs even when the AI returned 0 proposed changes.
    plan, note_changes = apply_note_overrides(plan, coach_changed)
    all_applied = note_changes + applied

    if all_applied or tidied:
        # Write updated plan back
        PLAN_FILE.write_text(json.dumps(plan, indent=2, ensure_ascii=False))
        print(f"\nPlan updated → {PLAN_FILE}")
    if not all_applied:
        print("Nothing to apply — no session changes.")
        ICS_OUT.unlink(missing_ok=True)
    print(f"Note-driven: {len(note_changes)}  |  AI-applied: {len(applied)}  |  AI-skipped: {len(skipped)}")

    # Write ICS of changed sessions
    write_ics(all_applied)

    # Stamp the coaching json so the dashboard can show applied state
    if COACHING_FILE.exists():
        coaching["applied_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
        coaching["applied_count"] = len(all_applied)
        COACHING_FILE.write_text(json.dumps(coaching, indent=2))


if __name__ == "__main__":
    main()
