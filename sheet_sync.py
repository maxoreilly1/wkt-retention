"""
Google Sheet: read the admins' call outcomes, apply them to ServiceM8 notes, rewrite the lists.

Tabs: Settings, Dashboard, Call List (0-3 / 3-12 / 12-24 / 24+ Months Overdue),
Cold Outreach List.

Call list columns A-N: Client Name, Phone, Email, Address, Last Service Date, Warranty Expiry
(= due date), Months Overdue, Last Service Type, Client UUID (hidden), Call Count, Do This Now,
Outcome, Callback Date (hidden, unused), Notes. The call guide starts at column P.

Calling process the lists enforce (Dec 2026):
  - every customer is called 4 times (MAX_CALLS). Each No answer adds 1.
  - order: lowest Call Count, then most recent. Customers already on 4 calls sit at the bottom.
    Reps always call the first row without an Outcome (shown in green).
  - each row's Outcome dropdown only offers the follow-up for that call (FU1, FU2, FU3, quote).
  - after call 4 and the quote, the customer comes off the lists for SUPPRESS_DAYS (6 months).
  - Callback requested also takes them off for 6 months: the admin team track callbacks on their
    own list, so there are no callback dates or callback priority here.
  - only Outcome and Notes can be edited by reps.
Calls made before the customer's last service don't count towards the 4.

First live run: the old single "0-12" tab is split into "0-3" and "3-12" (split_old_tab) and each
call tab is changed to the layout above (setup_tab). Both happen once, by themselves. In the
ServiceM8 notes 0-3 and 3-12 still share bucket "0-12", so existing call counts carry on.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Optional

import config
import notes_block
from customers import Snapshot, Customer, ColdLead, bucket_for, build_customers

log = logging.getLogger("sheet_sync")

CALL_TABS = {
    "0-3":   "Call List (0-3 Months Overdue)",
    "3-12":  "Call List (3-12 Months Overdue)",
    "12-24": "Call List (12-24 Months Overdue)",
    "24+":   "Call List (24+ Months Overdue)",
}
OLD_TAB = "Call List (0-12 Months Overdue)"      # replaced by the 0-3 and 3-12 tabs
SPLIT_TABS = (CALL_TABS["0-3"], CALL_TABS["3-12"])
COLD_TAB = "Cold Outreach List"
OUTCOME_TABS = list(CALL_TABS.values()) + [COLD_TAB]
TRUTHY = ("TRUE", "YES", "Y", "1", "ON")

MAX_CALLS = 4        # call lists only; the Cold Outreach List still uses config.NO_ANSWER_LIMIT
# who can edit locked cells: Max O'Reilly, Max Horvath and this bot (it must stay on the list)
LOCK_EDITORS = ["maxxoreilly@gmail.com", "maxhorvath187@gmail.com",
                "wkt-retention-bot@we-kill-termites-471100.iam.gserviceaccount.com"]
HEADERS = ["Client Name", "Phone", "Email", "Address", "Last Service Date", "Warranty Expiry",
           "Months Overdue", "Last Service Type", "Client UUID", "Call Count", "Do This Now",
           "Outcome", "Callback Date", "Notes"]
NCOLS = len(HEADERS)
QUOTE_SENT = "Quote sent"
LAYOUT_DONE = "Only Outcome and Notes can be edited"
CALL_BUCKETS = ("0-12", "12-24", "24+")

_sheet = None
_snap = None            # set by apply_outcomes: the notes the lists are built from
_applied = set()        # clients whose outcome was applied this run


def sheet():
    global _sheet
    if _sheet is None:
        import gspread
        _sheet = gspread.service_account(filename=config.GSHEET_CREDS).open_by_key(config.SHEET_ID)
    return _sheet


def tab(name):
    return sheet().worksheet(name)


def list_for(overdue_months):
    """Which call list a customer goes on. 0-3 = months 0 to 3 inclusive, the same cut-off as
    Brevo's overdue_0_3 / overdue_3_12 stages and the Dashboard."""
    b = bucket_for(overdue_months)
    if b == "0-12":
        return "0-3" if overdue_months <= 3 else "3-12"
    return b


# ── settings ─────────────────────────────────────────────────────────────────
@dataclass
class Settings:
    kill_switch: bool = True                 # fail-safe: paused unless the sheet says OFF
    dnc_overrides: list = field(default_factory=list)


def read_settings() -> Settings:
    s = Settings()
    try:
        rows = tab("Settings").get_all_values()
    except Exception as e:                                       # noqa: BLE001
        log.error(f"Settings unreadable, staying paused: {e}")
        return s
    for r in rows[1:]:
        if len(r) < 2:
            continue
        k, v = r[0].strip(), r[1].strip()
        if k == "Kill Switch":
            s.kill_switch = v.upper() != "OFF"
        elif k.startswith("DNC Override") and v:
            s.dnc_overrides.append(v)
    log.info(f"Settings: kill_switch={'ON' if s.kill_switch else 'OFF'}, dnc_overrides={len(s.dnc_overrides)}")
    return s


def write_last_run(text):
    try:
        t = tab("Settings")
        for i, r in enumerate(t.get_all_values()):
            if r and r[0].strip() == "Last Run Timestamp":
                t.update_cell(i + 1, 2, text)
                return
    except Exception as e:                                       # noqa: BLE001
        log.error(f"Could not write Last Run Timestamp: {e}")


# ── outcomes ─────────────────────────────────────────────────────────────────
@dataclass
class Outcome:
    tab: str
    client_uuid: str
    outcome: str
    callback_date: Optional[date]


def _parse_date(s):
    s = (s or "").strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _old_tab_exists():
    return any(w.title == OLD_TAB for w in sheet().worksheets())


def read_outcomes():
    """Returns (outcomes, tabs_read_ok). Each tab is read exactly once.
    Before the split, the old 0-12 tab is read in place of the 0-3 and 3-12 tabs."""
    outcomes, ok = [], set()
    names = OUTCOME_TABS
    if _old_tab_exists():
        names = [OLD_TAB] + [n for n in OUTCOME_TABS if n not in SPLIT_TABS]
    for name in names:
        try:
            rows = tab(name).get_all_values()
        except Exception as e:                                   # noqa: BLE001
            log.error(f"Could not read {name}: {e} (tab will not be rewritten)")
            continue
        ok.add(name)
        if not rows:
            continue
        h = [c.strip() for c in rows[0]]
        try:
            iu, io, ic = h.index("Client UUID"), h.index("Outcome"), h.index("Callback Date")
        except ValueError:
            log.error(f"{name}: missing Client UUID / Outcome / Callback Date headers")
            ok.discard(name)
            continue
        for r in rows[1:]:
            if len(r) > io and r[io].strip() and len(r) > iu and r[iu].strip():
                outcomes.append(Outcome(name, r[iu].strip(), r[io].strip(),
                                        _parse_date(r[ic]) if len(r) > ic else None))
    if OLD_TAB in ok:
        ok |= set(SPLIT_TABS)
    log.info(f"Read {len(outcomes)} outcome(s) from the call lists")
    return outcomes, ok


def _bucket_of_tab(name):
    """Bucket label stored in the ServiceM8 notes (0-3 and 3-12 share "0-12")."""
    if name == OLD_TAB or name in SPLIT_TABS:
        return "0-12"
    for b, t in CALL_TABS.items():
        if t == name:
            return b
    return "cold-outreach"


def _calls_made(blk, last_service=None):
    """Calls logged across all the call lists since the customer's last service."""
    return sum(a.count for a in blk.attempts if a.bucket in CALL_BUCKETS
               and (last_service is None or a.last_attempt > last_service))


def _reset_calls(blk):
    for b in CALL_BUCKETS:
        blk.reset_attempts(b)


def apply_outcomes(snap: Snapshot, outcomes, today: date):
    """Apply outcomes to the in-memory notes (saved later by customers.save_notes).
    Returns {client_uuid: tab} for every client touched."""
    global _snap
    _snap = snap
    _applied.clear()
    last_service = {c.client_uuid: c.last_service for c in build_customers(snap, today)}
    touched = {}
    for o in outcomes:
        cn = snap.note_for(o.client_uuid)
        blk = cn.parsed.block
        b = _bucket_of_tab(o.tab)
        v = o.outcome.lower()
        call_list = b in CALL_BUCKETS
        last = last_service.get(o.client_uuid)
        if call_list and last:                   # calls from before the last service are finished with
            blk.attempts = [a for a in blk.attempts
                            if a.bucket not in CALL_BUCKETS or a.last_attempt > last]
        off_until = today + timedelta(days=config.SUPPRESS_DAYS)
        if v == "booked":
            blk.bookings.append(notes_block.Booking(today, b))
            if call_list:
                _reset_calls(blk)
        elif v == "not interested" or (call_list and v == "callback requested"):
            # callbacks are tracked on the admin team's own list, so they just come off this one
            blk.declines.append(notes_block.Decline(today, b, off_until))
            if call_list:
                _reset_calls(blk)
        elif v == "callback requested":          # Cold Outreach List, as before
            if not o.callback_date:
                log.warning(f"  {o.client_uuid[:8]}: callback requested with no date, ignored")
                continue
            blk.callbacks.append(notes_block.Callback(today, o.callback_date, b))
        elif call_list and v.startswith(QUOTE_SENT.lower()):
            blk.declines.append(notes_block.Decline(today, b, off_until))
            _reset_calls(blk)
        elif call_list and v.startswith("no answer"):
            blk.add_no_answer(b, today)
            if "quote sent" in v:                # call 4 done and quote sent: off for 6 months
                blk.declines.append(notes_block.Decline(today, b, off_until))
                _reset_calls(blk)
        elif v == "no answer":                   # Cold Outreach List, as before
            if blk.add_no_answer(b, today) >= config.NO_ANSWER_LIMIT:
                blk.declines.append(notes_block.Decline(today, b, off_until))
                blk.reset_attempts(b)
        elif v == "do not contact":
            blk.contact_status = "Do Not Contact"
        else:
            log.warning(f"  {o.client_uuid[:8]}: unknown outcome {o.outcome!r}, ignored")
            continue
        cn.dirty = True
        touched[o.client_uuid] = o.tab
        _applied.add(o.client_uuid)
    return touched


def apply_dnc_overrides(snap: Snapshot, uuids):
    for cu in uuids:
        cn = snap.note_for(cu)
        if not cn.parsed.block.is_dnc():
            cn.parsed.block.contact_status = "Do Not Contact"
            cn.dirty = True


# ── writing the lists ────────────────────────────────────────────────────────
def _clear_saved(name):
    """For a tab that can't be rewritten this run: blank the outcomes already saved to ServiceM8, so
    the next run doesn't count those calls twice. Outcomes that failed to save stay put."""
    try:
        t = tab(name)
        rows = t.get_all_values()
        h = [c.strip() for c in rows[0]]
        iu, io, ic = h.index("Client UUID"), h.index("Outcome"), h.index("Callback Date")
        a1 = lambda i, c: f"{chr(65 + c)}{i}"                             # noqa: E731
        done = [i for i, r in enumerate(rows[1:], 2) if r[io].strip() and r[iu].strip() in _applied
                and not _snap.note_for(r[iu].strip()).dirty]
        if done:
            t.batch_clear([x for i in done for x in (a1(i, io), a1(i, ic))])
        log.info(f"{name}: cleared {len(done)} outcome(s) already saved")
    except Exception as e:                                       # noqa: BLE001
        log.error(f"{name}: could not clear saved outcomes: {e}")


def split_old_tab(skip_tabs):
    """One-off: turn the old 0-12 tab into 0-3 (renamed) and 3-12 (a copy placed right after it),
    keeping formatting, dropdowns and the call guide. Sent as one request, so it either all
    happens or none of it does. Returns the tabs that must not be rewritten this run."""
    if not _old_tab_exists():
        return set()
    if set(skip_tabs) & {OLD_TAB, *SPLIT_TABS}:      # not read properly, or notes failed to save
        log.warning(f"{OLD_TAB}: not split yet (tab unreadable or some outcomes failed to save), retrying next run")
        _clear_saved(OLD_TAB)
        return set(SPLIT_TABS)
    old = tab(OLD_TAB)
    used = {w.id for w in sheet().worksheets()}
    new_id = next(i for i in range(old.id + 1, old.id + 1000) if i not in used)
    clear = [{"updateCells": {"range": {"sheetId": i, "startRowIndex": 1, "startColumnIndex": 0,
                                        "endColumnIndex": 13}, "fields": "userEnteredValue"}}
             for i in (old.id, new_id)]
    try:
        sheet().batch_update({"requests": [
            {"duplicateSheet": {"sourceSheetId": old.id, "insertSheetIndex": old.index + 1,
                                "newSheetId": new_id, "newSheetName": SPLIT_TABS[1]}},
            {"updateSheetProperties": {"properties": {"sheetId": old.id, "title": SPLIT_TABS[0]},
                                       "fields": "title"}}] + clear})
    except Exception as e:                                       # noqa: BLE001
        log.error(f"Could not split {OLD_TAB}: {e}")
        _clear_saved(OLD_TAB)
        return set(SPLIT_TABS)
    log.info(f"Split {OLD_TAB} into {SPLIT_TABS[0]} and {SPLIT_TABS[1]}")
    return set()


def _rewrite(name, rows, ncols):
    import gspread
    t = tab(name)
    if t.row_count > 1:
        t.batch_clear([f"A2:{gspread.utils.rowcol_to_a1(t.row_count, ncols)}"])
    if rows:
        if t.row_count < len(rows) + 1:
            t.add_rows(len(rows) + 1 - t.row_count)
        t.update(values=rows, range_name="A2")
    log.info(f"{name}: wrote {len(rows)} row(s)")


def _step(calls):
    """What the rep must do on this row -> (Do This Now text, no-answer option). Kept short: the
    double call and "email AND text" are spelled out in the call guide."""
    n = calls + 1
    if n > MAX_CALLS:
        return "Don't call. Send quote via SMS and email", QUOTE_SENT
    follow = "quote" if n == MAX_CALLS else f"FU{n}"
    return f"If customer doesn't answer, send {follow} via SMS and email", f"No answer, {follow} sent"


def _call_lists(customers: list[Customer]):
    """{list: [(row values, no-answer option)]}, in the order the reps should work."""
    out = {b: [] for b in CALL_TABS}
    for c in customers:
        if c.status != "overdue":
            continue
        blk = _snap.block(c.client_uuid) if _snap else notes_block.BotBlock()
        calls = _calls_made(blk, c.last_service)
        text, option = _step(calls)
        out[list_for(c.overdue_months)].append(((calls, -c.due.toordinal()), [
            c.name, c.phone, c.email, ", ".join(c.address.split("\n")), c.last_service.isoformat(), c.due.isoformat(),
            str(c.overdue_months), c.last_service_type, c.client_uuid, str(calls), text,
            "", "", ""], option))
    return {b: [(row, opt) for _, row, opt in sorted(v, key=lambda x: x[0])] for b, v in out.items()}


def call_list_rows(customers: list[Customer]):
    return {b: [row for row, _ in v] for b, v in _call_lists(customers).items()}


def _set_dropdowns(name, options):
    """Outcome dropdown per row: only the follow-up that belongs to that row's call is offered."""
    t = tab(name)
    reqs, start = [], 0
    col = lambda r0, r1: {"sheetId": t.id, "startRowIndex": r0, "endRowIndex": r1,          # noqa: E731
                          "startColumnIndex": 11, "endColumnIndex": 12}
    for i in range(1, len(options) + 1):
        if i == len(options) or options[i] != options[start]:
            vals = ["Booked", "Callback requested", options[start], "Not interested", "Do not contact"]
            reqs.append({"setDataValidation": {"range": col(start + 1, i + 1), "rule": {
                "condition": {"type": "ONE_OF_LIST", "values": [{"userEnteredValue": v} for v in vals]},
                "strict": True, "showCustomUi": True}}})
            start = i
    if t.row_count > len(options) + 1:                           # empty rows below the list
        reqs.append({"setDataValidation": {"range": col(len(options) + 1, t.row_count)}})
    if reqs:
        sheet().batch_update({"requests": reqs})


# call guide lines (column P) that no longer match the process: old text -> new text
_GONE = "• Booked / Callback requested / Not interested / Do not contact / quote sent → gone tomorrow."
_COUNT = "• No answer → stays, Call Count goes up by 1 overnight."
_CALLBACK = "• Callback requested: put it on your callback list first. They won't be back on this list for 6 months."
GUIDE = {
    "1. Who to call next: the lowest Call Count who is highest on the list (most recent first).":
        "1. Who to call next: always the GREEN row. Work from the top down. Don't skip anyone.",
    "4. Still no answer? Send a text in ServiceM8:":
        "4. Still no answer? Send what the \"Do This Now\" column says, in ServiceM8:",
    "5. After every call, pick an Outcome.":
        "5. After every call, pick an Outcome. Only pick \"sent\" once you have actually sent it.",
    "• Booked / Not interested / Do not contact → gone tomorrow.": _GONE,
    "• Booked / Not interested / Do not contact / quote sent → gone tomorrow.": _GONE,
    "• No answer → stays, Call Count goes up by itself.": _COUNT,
    "• Every call adds 1 to Call Count overnight, callbacks included.": _COUNT,
    "• Only change Outcome (and Callback Date). Never touch anything else.": _CALLBACK,
    "• Callback requested needs a Callback Date. They come back to the top on that day. Red = date missing.":
        _CALLBACK,
}


def setup_tab(name):
    """One-off per tab: add Do This Now, colours and locking. One request, so all or nothing."""
    t = tab(name)
    if [c.strip() for c in t.row_values(1)[:NCOLS]] == HEADERS:
        return
    meta = next(s for s in sheet().fetch_sheet_metadata()["sheets"] if s["properties"]["sheetId"] == t.id)
    rng = lambda r0=None, r1=None, c0=None, c1=None: {k: v for k, v in {                    # noqa: E731
        "sheetId": t.id, "startRowIndex": r0, "endRowIndex": r1,
        "startColumnIndex": c0, "endColumnIndex": c1}.items() if v is not None}
    text = lambda s: {"userEnteredValue": {"stringValue": s}}                               # noqa: E731
    rgb = lambda r, g, b: {"red": r, "green": g, "blue": b}                                 # noqa: E731
    width = lambda c, px: {"updateDimensionProperties": {                                   # noqa: E731
        "range": {"sheetId": t.id, "dimension": "COLUMNS", "startIndex": c, "endIndex": c + 1},
        "properties": {"pixelSize": px}, "fields": "pixelSize"}}
    colour = lambda i, ranges, formula, fmt: {"addConditionalFormatRule": {"index": i, "rule": {  # noqa: E731
        "ranges": ranges, "booleanRule": {"condition": {
            "type": "CUSTOM_FORMULA", "values": [{"userEnteredValue": formula}]}, "format": fmt}}}}

    reqs = [
        {"updateCells": {"range": rng(1, None, 0, NCOLS), "fields": "userEnteredValue"}},
        {"setDataValidation": {"range": rng(1, None, 10, NCOLS)}},
        {"copyPaste": {"source": rng(0, 1, 11, 12), "destination": rng(0, 1, 10, NCOLS),
                       "pasteType": "PASTE_FORMAT"}},
        {"updateCells": {"range": rng(0, 1, 0, NCOLS), "fields": "userEnteredValue",
                         "rows": [{"values": [text(h) for h in HEADERS]}]}},
        {"repeatCell": {"range": rng(1, None, 10, 11), "cell": {"userEnteredFormat": {
            "wrapStrategy": "WRAP", "textFormat": {"bold": True}}},
            "fields": "userEnteredFormat.wrapStrategy,userEnteredFormat.textFormat.bold"}},
        {"updateDimensionProperties": {
            "range": {"sheetId": t.id, "dimension": "COLUMNS", "startIndex": 8, "endIndex": 9},
            "properties": {"hiddenByUser": True}, "fields": "hiddenByUser"}},
        width(9, 80), width(10, 320), width(11, 250), width(12, 110), width(13, 160),
        {"updateDimensionProperties": {
            "range": {"sheetId": t.id, "dimension": "COLUMNS", "startIndex": 12, "endIndex": 13},
            "properties": {"hiddenByUser": True}, "fields": "hiddenByUser"}},
        # grey: done. green: the one to call next.
        colour(0, [rng(1, None, 0, NCOLS)], '=$L2<>""',
               {"backgroundColor": rgb(0.9, 0.9, 0.9), "textFormat": {"foregroundColor": rgb(0.5, 0.5, 0.5)}}),
        colour(1, [rng(1, None, 0, 2), rng(1, None, 9, 12)],
               '=AND($I2<>"",$L2="",COUNTBLANK($L$2:$L2)=1)', {"backgroundColor": rgb(0.6, 0.88, 0.6)}),
    ]
    for i, r in enumerate(t.col_values(16)):                     # call guide text
        if r.strip() in GUIDE:
            reqs.append({"updateCells": {"range": rng(i, i + 1, 15, 16), "fields": "userEnteredValue",
                                         "rows": [{"values": [text(GUIDE[r.strip()])]}]}})
    # lock everything except Outcome, Callback Date and Notes (update_layout then finishes the job)
    reqs += [{"deleteProtectedRange": {"protectedRangeId": p["protectedRangeId"]}}
             for p in meta.get("protectedRanges", [])]
    reqs.append({"addProtectedRange": {"protectedRange": {
        "range": {"sheetId": t.id}, "unprotectedRanges": [rng(1, None, 11, NCOLS)],
        "description": "Call list lock (first layout)", "warningOnly": False,
        "editors": {"users": LOCK_EDITORS}}}})
    sheet().batch_update({"requests": reqs})
    log.info(f"{name}: new call process layout set up")


def update_layout(name):
    """One-off per tab: tidy formatting, no callback colours or dates. The lock's description
    (LAYOUT_DONE) marks a tab as finished, so column widths changed by hand later are left alone."""
    t = tab(name)
    meta = next(s for s in sheet().fetch_sheet_metadata()["sheets"] if s["properties"]["sheetId"] == t.id)
    locks = meta.get("protectedRanges", [])
    if any(p.get("description") == LAYOUT_DONE for p in locks):
        return
    rng = lambda r0, r1, c0, c1: {k: v for k, v in {                                        # noqa: E731
        "sheetId": t.id, "startRowIndex": r0, "endRowIndex": r1,
        "startColumnIndex": c0, "endColumnIndex": c1}.items() if v is not None}
    size = lambda dim, a, b, props: {"updateDimensionProperties": {                         # noqa: E731
        "range": {"sheetId": t.id, "dimension": dim, "startIndex": a, "endIndex": b},
        "properties": props, "fields": ",".join(props)}}
    fmt = lambda r, f: {"repeatCell": {"range": r, "cell": {"userEnteredFormat": f},        # noqa: E731
                                       "fields": ",".join(f"userEnteredFormat.{k}" for k in f)}}
    old = [i for i, r in enumerate(meta.get("conditionalFormats", []))
           if any("callback" in v.get("userEnteredValue", "").lower()
                  for v in r.get("booleanRule", {}).get("condition", {}).get("values", []))]
    reqs = [{"deleteConditionalFormatRule": {"sheetId": t.id, "index": i}} for i in reversed(old)]
    reqs += [
        {"setDataValidation": {"range": rng(1, None, 12, 13)}},
        fmt(rng(1, None, 0, NCOLS), {"wrapStrategy": "CLIP", "verticalAlignment": "MIDDLE",
                                     "textFormat": {"bold": False}}),
        fmt(rng(0, 1, 0, NCOLS), {"wrapStrategy": "WRAP", "verticalAlignment": "MIDDLE"}),
        fmt(rng(0, None, 6, 7), {"horizontalAlignment": "CENTER"}),
        fmt(rng(0, None, 9, 10), {"horizontalAlignment": "CENTER"}),
        size("ROWS", 0, 1, {"pixelSize": 38}),
        size("ROWS", 1, t.row_count, {"pixelSize": 24}),
        size("COLUMNS", 12, 13, {"hiddenByUser": True}),
    ]
    #        name phone email addr last  due  mths type  -   count do   outcome - notes
    widths = [130, 105, 110, 160, 85, 85, 70, 130, None, 60, 350, 165, None, 160]
    reqs += [size("COLUMNS", i, i + 1, {"pixelSize": w}) for i, w in enumerate(widths) if w]
    for i, r in enumerate(t.col_values(16)):                     # call guide text
        if r.strip() in GUIDE:
            reqs.append({"updateCells": {
                "range": rng(i, i + 1, 15, 16), "fields": "userEnteredValue",
                "rows": [{"values": [{"userEnteredValue": {"stringValue": GUIDE[r.strip()]}}]}]}})
    for p in locks:
        reqs.append({"updateProtectedRange": {"protectedRange": {
            "protectedRangeId": p["protectedRangeId"], "description": LAYOUT_DONE,
            "unprotectedRanges": [rng(1, None, 11, 12), rng(1, None, 13, 14)]},
            "fields": "description,unprotectedRanges"}})
    sheet().batch_update({"requests": reqs})
    log.info(f"{name}: layout tidied")


def cold_rows(cold: list[ColdLead]):
    return [[c.name, c.phone, c.email, c.address, c.last_date.isoformat(), str(c.months_since),
             c.job_type, c.source, c.client_uuid, "", "", ""]
            for c in sorted(cold, key=lambda c: c.last_date, reverse=True)]


def dashboard_rows(customers: list[Customer], cold: list[ColdLead], today: date):
    n = lambda f: sum(1 for c in customers if f(c))                       # noqa: E731
    ov = lambda lo, hi: n(lambda c: c.status == "overdue" and lo <= c.overdue_months <= hi)  # noqa: E731
    return [
        ["CUSTOMERS BY STATUS", "", "", f"as of {today.isoformat()}"],
        ["Not due yet", str(n(lambda c: c.status == "active")), "", "due = last service + 12 months"],
        ["0-3 months overdue", str(ov(0, 3)), "", ""],
        ["4-12 months overdue", str(ov(4, 12)), "", ""],
        ["13-24 months overdue", str(ov(13, 24)), "", ""],
        ["24+ months overdue", str(ov(25, 10 ** 6)), "", ""],
        ["Booked", str(n(lambda c: c.status == "booked")), "", "admin-marked or open work order"],
        ["Paused", str(n(lambda c: c.status == "paused")), "", "declined, callback pending or re-engagement"],
        ["Do Not Contact", str(n(lambda c: c.status == "dnc")), "", ""],
        ["Cold outreach", str(len(cold)), "", "never converted + re-engagement"],
    ]


def write_lists(customers, cold, today, skip_tabs):
    skip_tabs = set(skip_tabs) | split_old_tab(skip_tabs)
    split_done = not _old_tab_exists()
    for b, items in _call_lists(customers).items():
        name = CALL_TABS[b]
        if name in SPLIT_TABS and not split_done:
            log.warning(f"{name}: not written, {OLD_TAB} hasn't been split yet")
            continue
        if name in skip_tabs:
            log.warning(f"{name}: NOT rewritten (keeps admin outcomes that failed to save)")
            _clear_saved(name)
            continue
        try:
            setup_tab(name)
        except Exception as e:                                   # noqa: BLE001
            log.error(f"{name}: layout setup failed, list not rewritten: {e}")
            _clear_saved(name)
            continue
        _rewrite(name, [row for row, _ in items], NCOLS)
        try:
            update_layout(name)
        except Exception as e:                                   # noqa: BLE001
            log.error(f"{name}: layout not tidied: {e}")
        try:
            _set_dropdowns(name, [opt for _, opt in items])
        except Exception as e:                                   # noqa: BLE001
            log.error(f"{name}: dropdowns not updated: {e}")
    if COLD_TAB in skip_tabs:
        log.warning(f"{COLD_TAB}: NOT rewritten (keeps admin outcomes that failed to save)")
        _clear_saved(COLD_TAB)
    else:
        _rewrite(COLD_TAB, cold_rows(cold), 12)
    try:
        _rewrite("Dashboard", dashboard_rows(customers, cold, today), 4)
    except Exception as e:                                       # noqa: BLE001
        log.error(f"Dashboard write failed: {e}")
