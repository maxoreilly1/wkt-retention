"""
WKT Sales Dashboard
-------------------
Fills the "Sales Dashboard" tab of the WKT Demand Database with:
    DAILY and MONTHLY per rep: Dials | Answered | Bookings | Cancelled | Net bookings |
        Revenue booked | Net revenue | Close rate (net bookings / answered calls)
    BOOKING LOG: every booking, Booked or Cancelled
    OUTBOUND CLOSER BONUS: monthly net revenue vs BONUS_TIERS, outbound reps only
    RECORDS: best month ever by net revenue, outbound and inbound separate
    UPSELL LOG

Data sources
  - ServiceM8  -> bookings + revenue
  - RingCentral -> outbound dials

How a "booking" is counted
  ServiceM8 doesn't record who CREATED a booking, only who last edited it.
  So this script keeps a list of every job that has ever been scheduled
  (dashboard_state.json). A job counts as a booking ONLY the first time it
  ever gets a scheduled booking. It's credited to whoever scheduled it, on
  that day.
    - Reschedules never count (the job was already booked before).
    - Fix-up jobs never count (matched by item / description keywords below).
    - Every other job counts (inc. German cockroach Treatment 2, warranty
      inspections, etc.).

Lives in ~/wkt-retention on the Lightsail server. Cron runs it hourly, 7am-7pm.

First run:  ~/venv/bin/python sales_dashboard.py --seed
            (marks every job ALREADY booked as "seen", so history isn't
             counted as new bookings. Run this once only.)
Every run:  ~/venv/bin/python sales_dashboard.py
Calls:      ~/venv/bin/python sales_dashboard.py --backfill-calls 30
            (fills Dials + Answered for the last 30 days; run once after updating)
Check GST:  ~/venv/bin/python sales_dashboard.py --check-job 12345
            (prints what the script reads as the total for job #12345, so
             you can compare with the Billing tab in ServiceM8)
"""

import argparse
import base64
import json
import re
import os
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import gspread
import requests
from google.oauth2.service_account import Credentials

# ============================================================
# SETTINGS
# Keys come from ~/wkt-retention/.env (same file the retention bot uses):
#   SM8_API_KEY=...          (already there)
#   RC_CLIENT_ID=...         (add)
#   RC_CLIENT_SECRET=...     (add)
#   RC_JWT=...               (add)
# ============================================================
from pathlib import Path
HERE = Path(__file__).resolve().parent
try:
    from dotenv import load_dotenv
    load_dotenv(HERE / ".env")
except ImportError:
    pass

SM8_API_KEY = os.getenv("SM8_API_KEY", "")
RC_CLIENT_ID = os.getenv("RC_CLIENT_ID", "")
RC_CLIENT_SECRET = os.getenv("RC_CLIENT_SECRET", "")
RC_JWT = os.getenv("RC_JWT", "")
RC_SERVER = "https://platform.ringcentral.com"

GOOGLE_SA_FILE = os.getenv("GSHEET_CREDS", str(HERE / "gcp-service-account.json"))
DASHBOARD_SHEET_ID = os.getenv("SHEET_ID", "1ZYlZqqL2fNN1--t282adwLe1vnUfaEUIOjsaQDViWjU")
DASHBOARD_TAB = "Sales Dashboard"

# Phone reps: name -> ServiceM8 staff UUID + their name exactly as RingCentral shows it.
# Add new reps here.
# role: "outbound" (return customers + no-answer leads) or "inbound" (new enquiries).
REPS = {
    "Nathan Jensen": {"sm8_uuid": "6167d436-2284-446b-bf6d-223e48de1b7a", "rc_name": "Nathan Jensen",
                      "role": "inbound"},
    "Jesse Lal":     {"sm8_uuid": "01a20635-d7df-785b-93ba-5aa6078d558b", "rc_name": "Jesse Lal",
                      "role": "outbound"},
}

# Outbound closer bonus: (net revenue booked in the month inc GST, bonus that month)
BONUS_TIERS = [(80000, 1000), (91000, 2000), (102000, 3000), (113000, 4000), (124000, 5000)]

# A call counts as "answered" when RingCentral says it connected AND it lasted at least this
# many seconds (filters out quick voicemail pick-ups and hang-ups).
ANSWERED_MIN_SECONDS = 30

# Show bookings made by people NOT in REPS (office, techs) as "Other: <name>"?
INCLUDE_OTHER_STAFF = False

# Jobs whose item names or description contain any of these are fix-ups
FIXUP_KEYWORDS = ["fixup", "fix up", "fix-up"]

# If --check-job shows ServiceM8's total is EX GST, set this to True
TOTAL_IS_EX_GST = False

# Bookings made in the last N days are re-checked every run for cancellations
CANCEL_CHECK_DAYS = 30

# Upsell notes: a ServiceM8 job note that STARTS with "UPSELL", e.g.
#   UPSELL: rodents $199
#   upsell - combo instead of pest only $230
# The first $ amount in the note is the upsell value.
UPSELL_PREFIX = "upsell"

# How many past days of dials to refresh each run
DIAL_DAYS_TO_REFRESH = 3

STATE_FILE = str(HERE / "dashboard_state.json")
BRISBANE = timezone(timedelta(hours=10))  # no daylight saving in QLD

# ============================================================
# ServiceM8
# ============================================================
SM8 = "https://api.servicem8.com/api_1.0"


def sm8_get(path, params=None):
    import time
    for attempt in range(6):
        r = requests.get(f"{SM8}/{path}", params=params or {},
                         headers={"X-Api-Key": SM8_API_KEY, "Accept": "application/json"},
                         timeout=120)
        if r.status_code == 429 and attempt < 5:   # rate limited: wait and try again
            time.sleep(int(r.headers.get("Retry-After") or 0) or 10 * (attempt + 1))
            continue
        r.raise_for_status()
        return r.json()


def sm8_staff_names():
    return {s["uuid"]: f'{s.get("first", "")} {s.get("last", "")}'.strip()
            for s in sm8_get("staff.json")}


def sm8_job(job_uuid):
    return sm8_get(f"job/{job_uuid}.json")


def sm8_job_items(job_uuid):
    return sm8_get("jobmaterial.json",
                   {"$filter": f"job_uuid eq '{job_uuid}'"})


def is_fixup(job, items):
    text = (job.get("job_description") or "").lower()
    text += " " + " ".join((i.get("name") or "").lower() for i in items)
    return any(k in text for k in FIXUP_KEYWORDS)


def job_total_inc_gst(job):
    total = float(job.get("total_invoice_amount") or 0)
    return round(total * 1.1, 2) if TOTAL_IS_EX_GST else round(total, 2)


# ============================================================
# RingCentral
# ============================================================

def rc_token():
    basic = base64.b64encode(f"{RC_CLIENT_ID}:{RC_CLIENT_SECRET}".encode()).decode()
    r = requests.post(f"{RC_SERVER}/restapi/oauth/token",
                      headers={"Authorization": f"Basic {basic}"},
                      data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                            "assertion": RC_JWT}, timeout=60)
    r.raise_for_status()
    return r.json()["access_token"]


def rc_get(token, path, params=None):
    r = requests.get(f"{RC_SERVER}{path}", params=params or {},
                     headers={"Authorization": f"Bearer {token}"}, timeout=120)
    r.raise_for_status()
    return r.json()


def rc_outbound_calls_by_name(token, day_from, day_to):
    """Outbound voice calls per caller name per local date, from the account call log.
    Returns (dials, answered), each {name: {date: count}}."""
    start = datetime.combine(day_from, datetime.min.time(), BRISBANE)
    end = datetime.combine(day_to + timedelta(days=1), datetime.min.time(), BRISBANE)
    counts, page = defaultdict(lambda: defaultdict(int)), 1
    answered = defaultdict(lambda: defaultdict(int))
    while True:
        d = rc_get(token, "/restapi/v1.0/account/~/call-log", {
            "direction": "Outbound", "type": "Voice", "view": "Simple",
            "dateFrom": start.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
            "dateTo": end.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
            "perPage": 1000, "page": page})
        for c in d.get("records", []):
            name = (c.get("from") or {}).get("name") or ""
            t = datetime.fromisoformat(c["startTime"].replace("Z", "+00:00"))
            day = t.astimezone(BRISBANE).date().isoformat()
            counts[name][day] += 1
            if (c.get("result") or "").lower() in ("call connected", "accepted") \
                    and int(c.get("duration") or 0) >= ANSWERED_MIN_SECONDS:
                answered[name][day] += 1
        if not d.get("navigation", {}).get("nextPage"):
            return counts, answered
        page += 1


# ============================================================
# State
# ============================================================

def load_state():
    if not os.path.exists(STATE_FILE):
        return None
    with open(STATE_FILE) as f:
        return json.load(f)


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=1)
    os.replace(tmp, STATE_FILE)


# ============================================================
# Steps
# ============================================================

def seed():
    if load_state():
        sys.exit("Already seeded. Delete dashboard_state.json first if you really mean it.")
    print("Reading every booking in ServiceM8 (can take a minute)...")
    acts = sm8_get("jobactivity.json", {"$filter": "activity_was_scheduled eq 1"})
    seen = sorted({a["job_uuid"] for a in acts})
    now = datetime.now(BRISBANE).strftime("%Y-%m-%d %H:%M:%S")
    save_state({"seen_jobs": seen, "last_run": now, "bookings": [], "dials": {}})
    print(f"Seeded {len(seen)} already-booked jobs. From now on, new bookings count.")


def collect_new_bookings(state, staff_names):
    seen = set(state["seen_jobs"])
    # look back 2h past the last run so nothing slips through
    since = (datetime.strptime(state["last_run"], "%Y-%m-%d %H:%M:%S")
             - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
    acts = [a for a in sm8_get("jobactivity.json",
                               {"$filter": f"edit_date gt '{since}'"})
            if str(a.get("activity_was_scheduled")) == "1"]
    rep_by_uuid = {v["sm8_uuid"]: k for k, v in REPS.items()}

    # first (earliest-edited) active scheduled booking per unseen job
    first = {}
    for a in acts:
        if str(a.get("active")) != "1" or a["job_uuid"] in seen:
            continue
        if a["job_uuid"] not in first or a["edit_date"] < first[a["job_uuid"]]["edit_date"]:
            first[a["job_uuid"]] = a

    added = 0
    for job_uuid, a in first.items():
        seen.add(job_uuid)  # never count this job again, whatever happens below
        job = sm8_job(job_uuid)
        if is_fixup(job, sm8_job_items(job_uuid)):
            continue
        who = a.get("allocated_by_staff_uuid") or a.get("edit_by_staff_uuid") or ""
        rep = rep_by_uuid.get(who)
        if rep is None:
            if not INCLUDE_OTHER_STAFF:
                continue
            rep = "Other: " + staff_names.get(who, "Unknown")
        state["bookings"].append({
            "date": a["edit_date"][:10],
            "time": a["edit_date"][11:16],
            "rep": rep,
            "job_no": job.get("generated_job_id", ""),
            "job_uuid": job_uuid,
            "cancelled": False,
            "booked_for": (a.get("start_date") or "")[:16],
            "revenue": job_total_inc_gst(job),
        })
        added += 1
    state["seen_jobs"] = sorted(seen)
    return added


def is_cancelled(job):
    """Cancelled = job marked Unsuccessful, or deleted."""
    return job.get("status") == "Unsuccessful" or str(job.get("active", "1")) == "0"


def check_cancellations(state):
    """One bulk call: every job edited since the last run (or the last CANCEL_CHECK_DAYS on the
    first run). Any of our bookings in that list gets its Booked/Cancelled status refreshed."""
    if state.get("cancel_synced"):
        since = (datetime.strptime(state["last_run"], "%Y-%m-%d %H:%M:%S")
                 - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
    else:
        since = (datetime.now(BRISBANE) - timedelta(days=CANCEL_CHECK_DAYS)).strftime("%Y-%m-%d 00:00:00")
    jobs = sm8_get("job.json", {"$filter": f"edit_date gt '{since}'"})
    by_uuid = {j["uuid"]: j for j in jobs}
    by_no = {str(j.get("generated_job_id")): j for j in jobs}
    changed = 0
    for b in state["bookings"]:
        j = by_uuid.get(b.get("job_uuid")) or by_no.get(str(b.get("job_no")))
        if not j:
            continue
        b["job_uuid"] = j["uuid"]
        now = is_cancelled(j)
        if now != b.get("cancelled", False):
            b["cancelled"] = now
            changed += 1
    state["cancel_synced"] = True
    return changed


def collect_upsells(state):
    """Find new job notes starting with UPSELL written by a tracked rep."""
    state.setdefault("upsells", [])
    seen = set(state.setdefault("seen_notes", []))
    since = (datetime.strptime(state["last_run"], "%Y-%m-%d %H:%M:%S")
             - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
    rep_by_uuid = {v["sm8_uuid"]: k for k, v in REPS.items()}
    added = 0
    for n in sm8_get("note.json", {"$filter": f"edit_date gt '{since}'"}):
        text = (n.get("note") or "").strip()
        if (n["uuid"] in seen or str(n.get("active", "1")) != "1"
                or not text.lower().startswith(UPSELL_PREFIX)
                or (n.get("related_object") or "").lower() != "job"):
            continue
        rep = rep_by_uuid.get(n.get("edit_by_staff_uuid") or "")
        if rep is None:
            continue
        seen.add(n["uuid"])
        m = re.search(r"\$\s*([\d,]+(?:\.\d+)?)", text)
        amount = float(m.group(1).replace(",", "")) if m else 0.0
        job_no = ""
        try:
            job_no = sm8_job(n["related_object_uuid"]).get("generated_job_id", "")
        except requests.HTTPError:
            pass
        when = n.get("create_date") or n.get("edit_date") or ""
        what = re.sub(r"^\s*upsell\s*[:\-]?\s*", "", text, flags=re.I)[:120]
        state["upsells"].append({"date": when[:10], "rep": rep, "job_no": job_no,
                                 "what": what, "amount": amount})
        added += 1
    state["seen_notes"] = sorted(seen)
    return added


def collect_dials(state, days=DIAL_DAYS_TO_REFRESH):
    if not REPS:
        return
    token = rc_token()
    today = datetime.now(BRISBANE).date()
    day_from = today - timedelta(days=days - 1)
    counts, answered = rc_outbound_calls_by_name(token, day_from, today)
    state.setdefault("answered", {})
    for rep, cfg in REPS.items():
        name = cfg.get("rc_name", rep)
        for i in range(days):
            d = (day_from + timedelta(days=i)).isoformat()
            state["dials"].setdefault(d, {})[rep] = counts.get(name, {}).get(d, 0)
            state["answered"].setdefault(d, {})[rep] = answered.get(name, {}).get(d, 0)


def pct(n, d):
    return f"{n / d:.1%}" if d else ""


def bonus_for(net):
    return max([b for t, b in BONUS_TIERS if net >= t], default=0)


def next_tier(net):
    for t, b in BONUS_TIERS:
        if net < t:
            return t, b
    return None, None


def write_sheet(state):
    creds = Credentials.from_service_account_file(
        GOOGLE_SA_FILE, scopes=["https://www.googleapis.com/auth/spreadsheets"])
    sh = gspread.authorize(creds).open_by_key(DASHBOARD_SHEET_ID)

    blank = lambda: {"dials": 0, "answered": 0, "bookings": 0, "cancelled": 0,
                     "revenue": 0.0, "net_revenue": 0.0}
    keys = list(blank())
    rows = defaultdict(blank)
    for d, reps in state["dials"].items():
        for rep, n in reps.items():
            rows[(d, rep)]["dials"] = n
    for d, reps in state.get("answered", {}).items():
        for rep, n in reps.items():
            rows[(d, rep)]["answered"] = n
    for b in state["bookings"]:
        r = rows[(b["date"], b["rep"])]
        r["bookings"] += 1
        r["revenue"] += b["revenue"]
        if b.get("cancelled"):
            r["cancelled"] += 1
        else:
            r["net_revenue"] += b["revenue"]

    head = ["Rep", "Dials", "Answered", "Bookings", "Cancelled", "Net bookings",
            "Revenue booked", "Net revenue"]

    def line(first, rep, r):
        net = r["bookings"] - r["cancelled"]
        return [first, rep, r["dials"], r["answered"], r["bookings"], r["cancelled"], net,
                round(r["revenue"], 2), round(r["net_revenue"], 2)]

    daily = [["Date"] + head]
    for (d, rep) in sorted(rows, reverse=True):
        daily.append(line(d, rep, rows[(d, rep)]))

    mo = defaultdict(blank)
    for (d, rep), r in rows.items():
        m = mo[(d[:7], rep)]
        for k in keys:
            m[k] += r[k]
    monthly = [["Month"] + head]
    for (m, rep) in sorted(mo, reverse=True):
        monthly.append(line(m, rep, mo[(m, rep)]))

    log = [["Date booked", "Time", "Rep", "Job #", "Booked for", "Revenue", "Status"]]
    for b in sorted(state["bookings"], key=lambda b: (b["date"], b["time"]), reverse=True):
        log.append([b["date"], b["time"], b["rep"], b["job_no"], b["booked_for"], b["revenue"],
                    "Cancelled" if b.get("cancelled") else "Booked"])

    # Outbound closer bonus, per month, on net revenue
    this_month = datetime.now(BRISBANE).strftime("%Y-%m")
    outbound = [r for r, c in REPS.items() if c.get("role") == "outbound"]
    kpi = [["Month", "Rep", "Net revenue", "Bonus", "Next target", "Still to book"]]
    for (m, rep) in sorted(mo, reverse=True):
        if rep not in outbound:
            continue
        net = round(mo[(m, rep)]["net_revenue"], 2)
        t, b = next_tier(net)
        live = m == this_month and t is not None
        kpi.append([m, rep, net, bonus_for(net),
                    f"${t:,} for ${b:,}" if live else "", round(t - net, 2) if live else ""])
    kpi += [[""], ["Booked in month", "Bonus"]] + [[f"${t:,}+", b] for t, b in BONUS_TIERS]

    # Records: best month ever by net revenue, outbound and inbound kept separate
    rec = [["Type", "Rep", "Month", "Net revenue", "This month so far"]]
    for role in ("outbound", "inbound"):
        team = [r for r, c in REPS.items() if c.get("role") == role]
        cands = [(mo[k]["net_revenue"], k[0], k[1]) for k in mo if k[1] in team]
        if not cands:
            continue
        best, m, rep = max(cands)
        so_far = sum(mo[(this_month, r)]["net_revenue"] for r in team if (this_month, r) in mo)
        rec.append([role.title(), rep, m, round(best, 2), round(so_far, 2)])

    ups = [["Date", "Rep", "Job #", "What", "Amount"]]
    for u in sorted(state.get("upsells", []), key=lambda u: u["date"], reverse=True):
        ups.append([u["date"], u["rep"], u["job_no"], u["what"], u["amount"]])

    # layout: tables side by side, one blank column between each
    tables = [("DAILY", daily), ("MONTHLY", monthly), ("BOOKING LOG", log),
              ("OUTBOUND CLOSER BONUS", kpi), ("RECORDS (best month ever)", rec),
              ("UPSELL LOG", ups)]
    ws = sh.worksheet(DASHBOARD_TAB)
    total_cols = sum(max(len(x) for x in t) + 1 for _, t in tables)
    if ws.col_count < total_cols:
        ws.resize(cols=total_cols)
    last = gspread.utils.rowcol_to_a1(1, ws.col_count)[:-1]
    ws.batch_clear([f"A2:{last}"])
    updated = datetime.now(BRISBANE).strftime("%d %b %Y %I:%M %p")
    updates = [{"range": "A1", "values": [[
        f"SALES DASHBOARD (filled in automatically every hour, do not edit). Last updated: {updated}. "
        f"Answered = connected calls of {ANSWERED_MIN_SECONDS}s+."]]}]
    # number formats per table: (offset from table's first column, format)
    COUNT = {"type": "NUMBER", "pattern": "#,##0"}
    MONEY = {"type": "CURRENCY", "pattern": "$#,##0.00"}
    fmts = {"DAILY": [(2, 6, COUNT), (7, 8, MONEY)], "MONTHLY": [(2, 6, COUNT), (7, 8, MONEY)],
            "BOOKING LOG": [(5, 5, MONEY)], "OUTBOUND CLOSER BONUS": [(2, 3, MONEY), (5, 5, MONEY)],
            "RECORDS (best month ever)": [(3, 4, MONEY)], "UPSELL LOG": [(4, 4, MONEY)]}
    col, formats = 1, []
    for title, data in tables:
        a1 = gspread.utils.rowcol_to_a1(2, col)
        updates.append({"range": a1, "values": [[title]] + data})
        for lo, hi, f in (fmts.get(title, []) if len(data) > 1 else []):
            rng = (gspread.utils.rowcol_to_a1(4, col + lo) + ":"
                   + gspread.utils.rowcol_to_a1(len(data) + 2, col + hi))
            formats.append({"range": rng, "format": {"numberFormat": f}})
        col += max(len(x) for x in data) + 1
    ws.batch_update(updates, value_input_option="USER_ENTERED")
    formats.append({"range": "A2:ZZ3", "format": {"textFormat": {"bold": True}}})
    ws.batch_format(formats)


def check_job(job_no):
    jobs = sm8_get("job.json", {"$filter": f"generated_job_id eq '{job_no}'"})
    if not jobs:
        sys.exit(f"Job #{job_no} not found")
    j = jobs[0]
    print(f"Job #{job_no}: ServiceM8 total_invoice_amount = ${float(j.get('total_invoice_amount') or 0):,.2f}")
    print("Compare with the Billing tab total in ServiceM8.")
    print("If that matches the INC GST total, leave TOTAL_IS_EX_GST = False.")
    print("If it matches the EX GST subtotal, set TOTAL_IS_EX_GST = True.")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--seed", action="store_true")
    p.add_argument("--check-job")
    p.add_argument("--list-staff", action="store_true")
    p.add_argument("--backfill-calls", type=int, metavar="DAYS",
                   help="refresh dials + answered calls for the last N days, then update the sheet")
    args = p.parse_args()
    if args.list_staff:
        for uuid, name in sorted(sm8_staff_names().items(), key=lambda x: x[1]):
            print(f"{name:30} {uuid}")
        return
    if args.seed:
        return seed()
    if args.check_job:
        return check_job(args.check_job)

    state = load_state()
    if not state:
        sys.exit("Run once with --seed first.")
    if args.backfill_calls:
        collect_dials(state, args.backfill_calls)
        save_state(state)
        write_sheet(state)
        return print(f"Refreshed calls for the last {args.backfill_calls} days.")
    run_started = datetime.now(BRISBANE).strftime("%Y-%m-%d %H:%M:%S")
    added = collect_new_bookings(state, sm8_staff_names())
    cancelled = check_cancellations(state)
    upsells = collect_upsells(state)
    collect_dials(state)
    state["last_run"] = run_started
    save_state(state)
    write_sheet(state)
    print(f"Done. {added} new booking(s), {cancelled} status change(s), {upsells} new upsell(s).")


if __name__ == "__main__":
    main()
