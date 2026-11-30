"""
scripts/sync_gcal.py
Mirror the training plan (data/plan_full.json, AI coach changes included) into
a dedicated Google Calendar. Runs after apply_coaching.py in the workflows.

  - One event per planned session from today on; past events are never touched.
  - Event IDs come from (date, position that day), so every run updates events
    in place instead of duplicating them. A content hash means unchanged
    sessions cost nothing, and an event you move in Google keeps its new time
    until the coach changes that session.
  - AI-changed sessions keep their discipline colour and show the [AI] marker.
    Sessions the coach cancels become an all-day "❌ Skipped: ..." note.
  - Sessions that disappear from the plan are deleted. Only events this script
    created are managed (tagged tri=1); anything you add yourself is left alone.

One-off setup: a Google Cloud service account with the Calendar API enabled,
the calendar shared with the service account's email ("Make changes to
events"), and two GitHub Actions secrets:
  GCAL_SERVICE_ACCOUNT_JSON   the service account's JSON key (whole file)
  GCAL_CALENDAR_ID            the calendar's ID (Settings > Integrate calendar)
Without them this script does nothing, and it never fails the workflow.

Writes data/gcal_status.json, shown as a chip on the dashboard.
"""

import datetime as dt
import hashlib
import json
import os
import re
import time
import urllib.parse
from pathlib import Path
from zoneinfo import ZoneInfo

try:   # shared with apply_coaching.py: show only each session's newest coach note
    from apply_coaching import tidy_notes
except Exception as _e:
    tidy_notes = None
    print(f"WARNING: could not import apply_coaching ({_e}); coach notes shown as stored")

PLAN_FULL_FILE = Path("data/plan_full.json")
STATUS_FILE    = Path("data/gcal_status.json")
TZ             = "Europe/Malta"
API            = "https://www.googleapis.com/calendar/v3"
SCOPES         = ["https://www.googleapis.com/auth/calendar.events"]

# Default start times (the plan only has dates): weekday swims and gym 07:00,
# other weekday sessions 18:00, weekends 08:00. Same-day sessions that would
# overlap are pushed back to start when the previous one ends.
WEEKDAY_EARLY = ("swimming", "strength_training")
EARLY, EVENING, WEEKEND = 7 * 60, 18 * 60, 8 * 60

EMOJI  = {"swimming": "🏊", "cycling": "🚴", "running": "🏃", "strength_training": "💪"}
COLOR  = {"swimming": "7", "cycling": "10", "running": "9", "strength_training": "6"}  # Google colorIds
REST_COLOR, OTHER_COLOR = "8", "3"


class CalendarError(RuntimeError):
    pass


def local_today():
    return dt.datetime.now(ZoneInfo(TZ)).date()


def event_id(date_str, slot):
    """Stable Google event ID (base32hex: 0-9, a-v) for the slot-th session on a date."""
    return "tri" + hashlib.sha1(f"{date_str}#{slot}".encode()).hexdigest()[:24]


# ── Plan → event bodies ──────────────────────────────────────────────────────
def _ai_touched(s):
    summary, notes = str(s.get("summary") or ""), str(s.get("notes") or "")
    return summary.startswith(("[AI", "[Holiday]")) or notes.startswith("[Note-driven")


def _is_cancelled(s):
    """A session the coach (or a holiday note) turned into rest."""
    return s.get("discipline") == "rest" and str(s.get("summary") or "").startswith(("[AI", "[Holiday]"))


def _cancel_title(s):
    summary = str(s.get("summary") or "")
    if summary.startswith("[Holiday]"):
        return "❌ " + summary[len("[Holiday]"):].strip()
    m = re.search(r"Original:\s*(.+)", str(s.get("notes") or ""))
    return "❌ Skipped: " + (m.group(1).strip()[:70] if m else "planned session")


def _is_breathwork(s):
    return "breathwork" in str(s.get("summary") or "").lower()


def _start_minute(s, weekday):
    if _is_breathwork(s):
        return EVENING
    if weekday >= 5:
        return WEEKEND
    return EARLY if s.get("discipline") in WEEKDAY_EARLY else EVENING


def _description(s, ai):
    bits = [f"{s['duration_min']} min"] if s.get("duration_min") else []
    bits += [str(s[k]) for k in ("pace", "power", "distance") if s.get(k)]
    lines = ["🤖 Adjusted by the AI coach"] if ai else []
    if bits:
        lines.append(" · ".join(bits))
    if s.get("notes"):
        lines += ["", str(s["notes"]).strip()]
    lines += ["", "Synced from your TRI training plan. To change a session, tell your coach on the dashboard."]
    return "\n".join(lines).strip()


def _all_day(day, title, desc, color):
    return {"summary": title, "description": desc, "colorId": color, "transparency": "transparent",
            "start": {"date": day.isoformat()},
            "end":   {"date": (day + dt.timedelta(days=1)).isoformat()}}


def _timed(day, start_min, dur_min, title, desc, color):
    start = dt.datetime.combine(day, dt.time()) + dt.timedelta(minutes=start_min)
    end   = start + dt.timedelta(minutes=dur_min)
    return {"summary": title, "description": desc, "colorId": color, "transparency": "opaque",
            "start": {"dateTime": start.isoformat(timespec="seconds"), "timeZone": TZ},
            "end":   {"dateTime": end.isoformat(timespec="seconds"), "timeZone": TZ}}


def _finalise(eid, body):
    h = hashlib.sha1(json.dumps(body, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]
    return {**body, "id": eid, "status": "confirmed",
            "extendedProperties": {"private": {"tri": "1", "trihash": h}}}


def desired_events(plan, today):
    """Finalised Google event bodies keyed by event ID, for every session from today on."""
    by_date = {}
    for s in plan or []:
        if isinstance(s, dict) and str(s.get("date", "")) >= today.isoformat():
            by_date.setdefault(str(s["date"]), []).append(s)

    events = {}
    for date_str, sessions in sorted(by_date.items()):
        try:
            day = dt.date.fromisoformat(date_str)
        except ValueError:
            continue
        timed = []
        for slot, s in enumerate(sessions):          # plan order = stable slot numbers
            eid  = event_id(date_str, slot)
            disc = s.get("discipline") or "other"
            ai   = _ai_touched(s)
            if _is_cancelled(s):
                events[eid] = _all_day(day, _cancel_title(s), _description(s, True), REST_COLOR)
            elif disc == "rest" and not _is_breathwork(s):
                events[eid] = _all_day(day, f"😴 {s.get('summary') or 'Rest'}", _description(s, ai), REST_COLOR)
            else:
                timed.append((_start_minute(s, day.weekday()), slot, eid, s, disc, ai))
        cursor = 0
        for start, _slot, eid, s, disc, ai in sorted(timed, key=lambda t: (t[0], t[1])):
            start = max(start, cursor)
            try:
                dur = int(float(s.get("duration_min") or 60))
            except (TypeError, ValueError):
                dur = 60
            dur = min(max(dur, 15), 600)
            cursor = start + dur
            emoji = "🧘" if _is_breathwork(s) else EMOJI.get(disc, "⭐")
            color = REST_COLOR if disc == "rest" else COLOR.get(disc, OTHER_COLOR)
            title = f"{emoji} {s.get('summary') or disc.replace('_', ' ').title()}"
            events[eid] = _timed(day, start, dur, title, _description(s, ai), color)
    return {eid: _finalise(eid, body) for eid, body in events.items()}


# ── Google Calendar API ──────────────────────────────────────────────────────
def _rate_limited(r):
    try:
        reasons = {e.get("reason") for e in r.json()["error"].get("errors", [])}
    except Exception:
        return False
    return bool(reasons & {"rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded"})


def _call(session, method, url, sleep, **kw):
    """One API call, retried with backoff on rate limits and server errors."""
    for attempt in range(6):
        r = session.request(method, url, timeout=30, **kw)
        if r.status_code in (429, 500, 502, 503, 504) or (r.status_code == 403 and _rate_limited(r)):
            sleep(min(2 ** attempt, 32))
            continue
        return r
    return r


def _fail(r, what):
    try:
        msg = r.json()["error"]["message"]
    except Exception:
        msg = (getattr(r, "text", "") or "")[:200]
    hint = {
        404: "check GCAL_CALENDAR_ID, and that the calendar is shared with the service account's email",
        403: "share the calendar with the service account's email and choose 'Make changes to events'",
        401: "the service-account key was rejected; create a new JSON key and update GCAL_SERVICE_ACCOUNT_JSON",
    }.get(r.status_code, "see the Actions log")
    return CalendarError(f"{what} failed (HTTP {r.status_code}: {msg}). Fix: {hint}.")


def sync(session, calendar_id, plan, today, sleep=time.sleep, pause=0.1):
    """Make the calendar match the plan from today on. Returns change counts."""
    base = f"{API}/calendars/{urllib.parse.quote(calendar_id, safe='')}/events"
    want = desired_events(plan, today)

    # Everything this script manages from today on (deleted ones too, so
    # sessions that come back are restored rather than re-inserted).
    have, token = {}, None
    time_min = dt.datetime.combine(today, dt.time(), ZoneInfo(TZ)).isoformat()
    while True:
        params = {"timeMin": time_min, "privateExtendedProperty": "tri=1", "showDeleted": "true",
                  "singleEvents": "true", "maxResults": 2500}
        if token:
            params["pageToken"] = token
        r = _call(session, "GET", base, sleep, params=params)
        if r.status_code != 200:
            raise _fail(r, "Reading the calendar")
        data = r.json()
        for ev in data.get("items", []):
            have[ev["id"]] = ev
        token = data.get("nextPageToken")
        if not token:
            break

    counts = {"created": 0, "updated": 0, "deleted": 0, "unchanged": 0}
    for eid, body in want.items():
        ev = have.get(eid)
        same = (ev is not None and ev.get("status") != "cancelled"
                and (ev.get("extendedProperties") or {}).get("private", {}).get("trihash")
                == body["extendedProperties"]["private"]["trihash"])
        if same:
            counts["unchanged"] += 1
            continue
        if ev is None:
            r = _call(session, "POST", base, sleep, json=body)
            kind = "created"
            if r.status_code == 409:      # ID already used (e.g. deleted earlier) but not listed
                r = _call(session, "PUT", f"{base}/{eid}", sleep, json=body)
                kind = "updated"
        else:                              # changed, or deleted in Google: plan wins
            r = _call(session, "PUT", f"{base}/{eid}", sleep, json=body)
            kind = "updated"
        if r.status_code not in (200, 201):
            day = body["start"].get("date") or body["start"]["dateTime"][:10]
            raise _fail(r, f"Writing the {day} session")
        counts[kind] += 1
        sleep(pause)

    for eid, ev in have.items():
        if eid not in want and ev.get("status") != "cancelled":
            r = _call(session, "DELETE", f"{base}/{eid}", sleep)
            if r.status_code not in (200, 204, 404, 410):
                raise _fail(r, "Removing a session that left the plan")
            counts["deleted"] += 1
            sleep(pause)
    return counts


# ── Entry point ──────────────────────────────────────────────────────────────
def _write_status(**fields):
    STATUS_FILE.write_text(json.dumps(
        {"synced_at": dt.datetime.now(dt.timezone.utc).isoformat(), **fields}, indent=2))


def main():
    raw    = os.environ.get("GCAL_SERVICE_ACCOUNT_JSON", "").strip()
    cal_id = os.environ.get("GCAL_CALENDAR_ID", "").strip()
    if not raw or not cal_id:
        print("Google Calendar sync not set up (GCAL_SERVICE_ACCOUNT_JSON / GCAL_CALENDAR_ID): skipping.")
        return
    sa_email = None
    try:
        try:
            info = json.loads(raw)
        except json.JSONDecodeError:
            raise CalendarError("GCAL_SERVICE_ACCOUNT_JSON isn't valid JSON: paste the whole key file") from None
        sa_email = info.get("client_email")
        from google.oauth2 import service_account
        from google.auth.transport.requests import AuthorizedSession
        creds = service_account.Credentials.from_service_account_info(info, scopes=SCOPES)
        plan = json.loads(PLAN_FULL_FILE.read_text()) if PLAN_FULL_FILE.exists() else []
        if isinstance(plan, dict):
            plan = list(plan.values())
        if tidy_notes:
            tidy_notes(plan)   # even on syncs where apply_coaching.py hasn't run
        counts = sync(AuthorizedSession(creds), cal_id, plan, local_today())
    except Exception as e:
        msg = str(e) or type(e).__name__
        print(f"Google Calendar sync failed: {msg}")
        print(f"::warning title=Google Calendar sync failed::{msg}")
        _write_status(ok=False, error=msg, service_account=sa_email)
        return
    # Counts only: the repo is public, so its Actions logs are too.
    print("Google Calendar synced: " + ", ".join(f"{v} {k}" for k, v in counts.items()))
    _write_status(ok=True, error=None, service_account=sa_email, **counts)


if __name__ == "__main__":
    main()
