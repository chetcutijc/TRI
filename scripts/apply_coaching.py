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
import datetime as dt
from pathlib import Path

COACHING_FILE  = Path("data/ai_coaching.json")
PLAN_FILE      = Path("data/plan_full.json")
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


# ── Plan mutation ─────────────────────────────────────────────────────────────
def apply_change(session: dict, change: dict) -> dict:
    """
    Return a modified copy of *session* according to *change*.
    The original session dict is not mutated.
    """
    s = dict(session)
    ct = change.get("change_type", "replace")
    proposed = change.get("proposed_session", "")

    if ct == "skip":
        s["discipline"]   = "rest"
        s["summary"]      = "[AI coaching: session skipped — see reason below]"
        s["duration_min"] = 0
        s["notes"]        = f"[AI coaching skip] Reason: {change.get('reason', '')}\nOriginal: {change.get('current_session', '')}"
        s["pace"]         = None
        s["power"]        = None
        s["distance"]     = None

    elif ct == "decrease":
        s["summary"] = f"[AI ↓] {s.get('summary', '')}".strip()
        s["notes"]   = (
            f"[AI coaching — reduced load]\n"
            f"Proposed: {proposed}\n"
            f"Reason: {change.get('reason', '')}\n\n"
            + (s.get("notes") or "")
        )

    elif ct == "increase":
        s["summary"] = f"[AI ↑] {s.get('summary', '')}".strip()
        s["notes"]   = (
            f"[AI coaching — increased load]\n"
            f"Proposed: {proposed}\n"
            f"Reason: {change.get('reason', '')}\n\n"
            + (s.get("notes") or "")
        )

    else:   # replace / add / generic
        s["summary"] = f"[AI] {proposed[:80]}"
        s["notes"]   = (
            f"[AI coaching — {ct}]\n"
            f"Proposed: {proposed}\n"
            f"Reason: {change.get('reason', '')}\n\n"
            + (s.get("notes") or "")
        )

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
    if not proposed:
        print("No proposed changes in ai_coaching.json — nothing to apply.")
        ICS_OUT.unlink(missing_ok=True)
        return

    plan: list = json.loads(PLAN_FILE.read_text())
    if isinstance(plan, dict):
        plan = list(plan.values())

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
            # Insert a new session on that date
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
        applied.append(change)
        print(f"  {ct.upper():8s} {date_str} {discipline}: {change.get('proposed_session','')[:60]}")

    # Write updated plan back
    PLAN_FILE.write_text(json.dumps(plan, indent=2, ensure_ascii=False))
    print(f"\nPlan updated → {PLAN_FILE}")
    print(f"Applied: {len(applied)}  |  Skipped: {len(skipped)}")

    # Write ICS of changed sessions
    write_ics(applied)

    # Mark the coaching json as applied so the dashboard can show the right state
    coaching["applied_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
    coaching["applied_count"] = len(applied)
    COACHING_FILE.write_text(json.dumps(coaching, indent=2))


if __name__ == "__main__":
    main()
