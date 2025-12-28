import os
from fastapi import FastAPI, Header, HTTPException
from dotenv import load_dotenv

from app.db import get_supabase
from app.schemas import SyncRequest
from app.google_auth import router as google_auth_router

from app.google_tokens import get_valid_access_token
from app.google_calendar import fetch_events, mark_event_as_synced
from datetime import datetime
from app.utils import is_valid_lesson_event, parse_student_id, compute_blocks, billing_period, parse_ts, billing_period_dates

from decimal import Decimal
from collections import defaultdict
from datetime import timezone, timedelta

load_dotenv()

app = FastAPI(title="Tutor Billing Backend")
app.include_router(google_auth_router)


def require_internal_key(x_api_key: str | None):
    expected = os.getenv("INTERNAL_API_KEY")
    if not expected:
        raise RuntimeError("INTERNAL_API_KEY not set")
    if not x_api_key or x_api_key != expected:
        raise HTTPException(status_code=401, detail="Unauthorized")

@app.get("/health")
def health():
    return {"ok": True}

@app.get("/db/ping")
def db_ping(x_api_key: str | None = Header(default=None)):
    require_internal_key(x_api_key)
    sb = get_supabase()

    resp = sb.table("calendar_sync_state").select("*").limit(1).execute()
    return {"ok": True, "rows": resp.data}


@app.post("/calendar/sync")
async def calendar_sync(
    req: SyncRequest,
    x_api_key: str | None = Header(default=None)
):
    require_internal_key(x_api_key)
    sb = get_supabase()

    # Load sync-state
    res = (
        sb.table("calendar_sync_state")
        .select("*")
        .eq("user_email", req.user_email)
        .eq("calendar_id", req.calendar_id)
        .execute()
    )

    state = res.data[0] if res.data else None
    sync_token = state["sync_token"] if state else None


    sync_token = state["sync_token"] if state else None

    access_token = await get_valid_access_token()

    # Fetch events
    payload = await fetch_events(access_token, req.calendar_id, sync_token)

    items = payload.get("items", [])

    # Upsert events
    kept = 0
    skipped = 0
    for e in items:
        if not is_valid_lesson_event(e):
            skipped += 1

        sb.table("calendar_events").upsert({
            "id": e["id"],
            "calendar_id": req.calendar_id,
            "html_link": e.get("htmlLink"),
            "created": e.get("created"),
            "updated": e.get("updated"),
            "summary": e.get("summary"),
            "start_datetime": e.get("start", {}).get("dateTime"),
            "start_timezone": e.get("start", {}).get("timeZone"),
            "end_datetime": e.get("end", {}).get("dateTime"),
            "end_timezone": e.get("end", {}).get("timeZone"),
            "ical_uid": e.get("iCalUID"),
            "deleted": e.get("status") == "cancelled",
            "raw_json": e,
            "valid_event": is_valid_lesson_event(e),
        }).execute()

        try:
            await mark_event_as_synced(
                access_token=access_token,
                calendar_id=req.calendar_id,
                event=e,
            )
        except Exception as ex:
            # Does not break loop - failed sync confirmations handled separately
            print(f"Failed to mark event {e['id']} as synced:", ex)

        kept += 1

    # save new sync token
    sb.table("calendar_sync_state").upsert({
        "user_email": req.user_email,
        "calendar_id": req.calendar_id,
        "sync_token": payload.get("nextSyncToken"),
        "last_synced_at": datetime.utcnow().isoformat()
    }, on_conflict="user_email,calendar_id").execute()

    print("Fetching calendar:", req.calendar_id)
    return {
        "ok": True,
        "events_processed": len(items),
        "events_kept": kept,
        "events_skipped": skipped,
    }



@app.post("/lessons/materialize")
def materialize_lessons(
    req: SyncRequest,
    x_api_key: str | None = Header(default=None)
):
    require_internal_key(x_api_key)
    sb = get_supabase()

    # Load calendar events
    events = (
        sb.table("calendar_events")
        .select(
            "id, summary, start_datetime, end_datetime, deleted"
        )
        .eq("calendar_id", req.calendar_id)
        .eq("deleted", False)
        .execute()
        .data
    )

    materialized = 0
    skipped = 0
    errors: list[str] = []

    for e in events:
        event_id = e["id"]

        # Idempotency: skip if lesson already exists
        exists = (
            sb.table("lessons")
            .select("id")
            .eq("calendar_event_id", event_id)
            .execute()
            .data
        )

        if exists:
            continue

        summary = e.get("summary") or ""
        student_id = parse_student_id(summary)
        print(student_id)

        if not student_id:
            skipped += 1
            continue

        # Validate student exists
        student_res = (
            sb.table("students")
            .select("student_id, active")
            .eq("student_id", student_id)
            .execute()
        )

        if not student_res.data:
            errors.append(f"Unknown student_id: {student_id}")
            continue

        if not student_res.data[0]["active"]:
            errors.append(f"Inactive student_id: {student_id}")
            continue

        start_dt = e.get("start_datetime")
        end_dt = e.get("end_datetime")

        if not start_dt or not end_dt:
            skipped += 1
            continue

        blocks = compute_blocks(start_dt, end_dt)

        if blocks <= 0:
            skipped += 1
            continue

        # Insert lessons
        sb.table("lessons").insert({
            "calendar_event_id": event_id,
            "student_id": student_id,
            "start_time": start_dt,
            "end_time": end_dt,
            "blocks": float(blocks),
            "status": "pending",
            "charged": False,
        }).execute()

        materialized += 1
    print(skipped)
    print(materialized)
    print(errors)
    return {
        "ok": True,
        "materialized": materialized,
        "skipped": skipped,
        "errors": errors,
    }

@app.post("/students/sync")
def sync_students(
    payload: dict,
    x_api_key: str | None = Header(default=None)
):
    require_internal_key(x_api_key)
    sb = get_supabase()

    students = payload.get("students", [])
    if not students:
        return {"ok": True, "upserted": 0}

    upserted = 0
    errors = []

    for s in students:
        try:
            student_id = s["student_id"].strip().lower()
            if not student_id:
                raise ValueError("missing student_id")

            record = {
                "student_id": student_id,
                "company": s.get("company"),
                "first_name": s.get("first_name"),
                "last_name": s.get("last_name"),
                "parent_name": s.get("parent_name"),
                "active": s.get("active"),
                "rate_cents": s.get("rate_cents"),
                "registration_fee_charged": s.get("registration_fee_charged"),
                "credit_100_applied": s.get("credit_100_applied"),
                "fee_credit_notes": s.get("fee_credit_notes"),
            }

            sb.table("students").upsert(
                record,
                on_conflict="student_id"
            ).execute()

            upserted += 1

        except Exception as e:
            errors.append(f"{s.get('student_id')}: {str(e)}")

    return {
        "ok": True,
        "upserted": upserted,
        "errors": errors,
    }
@app.get("/students/list")
def list_students(x_api_key: str | None = Header(default=None)):
    require_internal_key(x_api_key)
    sb = get_supabase()

    students = (
        sb.table("students")
        .select(
            "student_id, company, first_name, last_name, parent_name, active, "
            "rate_cents, registration_fee_charged, credit_100_applied, fee_credit_notes"
        )
        .execute()
        .data
    )

    lessons = (
        sb.table("lessons")
        .select("student_id, blocks")
        .execute()
        .data
    )

    # Collect lifetime stats.
    stats = defaultdict(lambda: {
        "lesson_qty": 0,
        "total_blocks": Decimal("0"),
    })

    for l in lessons:
        sid = l["student_id"]
        if l["blocks"] is None:
            continue
        stats[sid]["lesson_qty"] += 1
        stats[sid]["total_blocks"] += Decimal(str(l["blocks"]))

    # Associate stats w/ students
    for s in students:
        sid = s["student_id"]
        blocks = stats[sid]["total_blocks"]
        rate = Decimal(str(s["rate_cents"] or 0))

        s["lifetime_lesson_qty"] = stats[sid]["lesson_qty"]
        s["lifetime_blocks"] = float(blocks)
        s["lifetime_billing_total"] = float((blocks * rate) / 100)

    return {
        "ok": True,
        "students": students,
    }


@app.post("/billing/materialize")
def materialize_billing(
    req: SyncRequest,
    x_api_key: str | None = Header(default=None)
):
    require_internal_key(x_api_key)
    sb = get_supabase()

    # Load lessons + students
    lessons = (
        sb.table("lessons")
        .select(
            "id, student_id, start_time, end_time, blocks, charged"
        )
        .execute()
        .data
    )

    students = {
        s["student_id"]: s
        for s in sb.table("students")
        .select(
            "student_id, company, first_name, last_name, parent_name, rate_cents"
        )
        .execute()
        .data
    }

    grouped = defaultdict(list)

        # Load adjustments
    adjustments = (
        sb.table("student_adjustments")
        .select(
            "student_id, adjustment_type, amount_cents, "
            "applied_year, applied_period, notes"
        )
        .execute()
        .data
    )

    adjustments_by_key = defaultdict(list)

    for a in adjustments:
        key = (
            a["student_id"],
            int(a["applied_year"]),
            int(a["applied_period"]),
        )
        adjustments_by_key[key].append(a)


    for l in lessons:
        sid = l["student_id"]
        if sid not in students:
            continue

        student = students[sid]
        start_dt = parse_ts(l["start_time"])
        if not start_dt:
            continue
        period = billing_period(start_dt, student["company"])

        key = (
            student["company"],
            period,
            sid,
        )
        grouped[key].append(l)

    rows = []
    now = datetime.now(timezone.utc)

    for (company, period, sid), items in grouped.items():
        student = students[sid]

        total_blocks = sum(Decimal(str(i["blocks"])) for i in items)
        rate_cents = Decimal(student["rate_cents"])
        total_cents = total_blocks * rate_cents

        dates = sorted(
            parse_ts(i["start_time"]).strftime("%m/%d/%y") for i in items
        )

        minutes = int(total_blocks * 50)

        description = (
            f"{student['first_name']}'s Lessons "
            f"{minutes}min. On {', '.join(dates)}"
        )

        # Period completion (Y/N) logic
        period_complete = False
        # Period complete if all lessons within period are in the past
        parsed_end_times = [
            parse_ts(i["end_time"])
            for i in items
            if parse_ts(i["end_time"]) is not None
        ]

        if parsed_end_times and all(et < now for et in parsed_end_times):
            period_complete = True


        year, period_num = period.split("-")

        year_i = int(year)
        period_i = int(period_num)

        adj_key = (sid, year_i, period_i)
        adj_items = adjustments_by_key.get(adj_key, [])

        adjustments_total_cents = sum(
            Decimal(a["amount_cents"]) for a in adj_items
        )

        adjustment_notes = "; ".join(
            f'{a["adjustment_type"]}: ${Decimal(a["amount_cents"]) / 100:.2f}'
            + (f' ({a["notes"]})' if a.get("notes") else "")
            for a in adj_items
        )

        adjusted_total_cents = total_cents + adjustments_total_cents


        billing_period_start_dt, billing_period_end_dt = billing_period_dates(
            year=int(year),
            period=int(period_num),
            company=company,
            tzinfo=timezone.utc,
        )

        date_range_str = (
            f"{billing_period_start_dt.strftime('%m/%d/%Y')} - "
            f"{(billing_period_end_dt - timedelta(days=1)).strftime('%m/%d/%Y')}"
        )

        # Charged = Yes if and only if every lesson in this period is charged
        lesson_charged_flags = [
            bool(i["charged"]) for i in items
        ]

        invoice_charged = (
            len(lesson_charged_flags) > 0
            and all(lesson_charged_flags)
        )

        rows.append({
            "Year": int(year),
            "Period #": int(period_num),
            "Student ID": sid,
            "Student Name": f"{student['first_name']} {student['last_name']}",
            "# of Lessons": len(items),
            "Total 50-min Blocks": float(total_blocks),
            "Rate per Block": float(rate_cents) / 100,
            "$575 Registration Fee": False,
            "$100 Credit": False,
            "Total Amount": float(total_cents) / 100,
            "Credit Card Name": student["parent_name"],
            "Auto-generated Description": description,
            "Charged": "Yes" if invoice_charged else "No",
            "Date Billed": "",
            "Notes": "",
            "Date Range": date_range_str,
            "Period Complete": period_complete,
            "Adjustments Total": float(adjustments_total_cents) / 100,
            "Adjusted Total Amount": float(adjusted_total_cents) / 100,
            "Adjustment Notes": adjustment_notes,
        })

    return {"ok": True, "rows": rows}

@app.get("/rockstar/lessons")
def get_rockstar_lessons(x_api_key: str | None = Header(default=None)):
    require_internal_key(x_api_key)
    sb = get_supabase()

    # Load students from Rockstar
    students = (
        sb.table("students")
        .select("student_id, first_name, last_name, rate_cents")
        .eq("company", "Rockstar")
        .execute()
        .data
    )

    student_map = {
        s["student_id"]: s for s in students
    }

    if not student_map:
        return {"ok": True, "rows": []}

    # Load lessons associated to relevant students
    lessons = (
        sb.table("lessons")
        .select("student_id, start_time, end_time, blocks")
        .in_("student_id", list(student_map.keys()))
        .execute()
        .data
    )

    rows = []

    for l in lessons:
        student = student_map.get(l["student_id"])
        if not student:
            continue

        start_dt = parse_ts(l["start_time"])
        end_dt = parse_ts(l["end_time"])
        if not start_dt or not end_dt:
            continue

        hours = float(l["blocks"]) * (50 / 60)

        rows.append({
            "date": start_dt.strftime("%m/%d/%Y"),
            "student": f"{student['last_name'].upper()}, {student['first_name']}",
            "subject": "Tutoring",
            "hours": round(hours, 2),
            "in_person": "N",         # Always online
            "rate": float(student["rate_cents"]) / 100,
        })

    return {
        "ok": True,
        "rows": rows
    }

@app.get("/lessons/flat")
def list_lessons_flat(x_api_key: str | None = Header(default=None)):
    require_internal_key(x_api_key)
    sb = get_supabase()

    # Load students
    students = (
        sb.table("students")
        .select("student_id, first_name, last_name, company")
        .execute()
        .data
    )

    student_map = {
        s["student_id"]: s for s in students
    }

    # Load lessons
    lessons = (
        sb.table("lessons")
        .select(
            "id, calendar_event_id, student_id, start_time, blocks, status, charged"
        )
        .order("start_time", desc=False)
        .execute()
        .data
    )

    rows = []

    for l in lessons:
        sid = l["student_id"]
        student = student_map.get(sid)
        if not student:
            continue

        start_dt = parse_ts(l["start_time"])
        if not start_dt:
            continue

        rows.append({
            "lesson_id": l["id"],
            "calendar_event_id": l["calendar_event_id"],
            "student_id": sid,
            "student_name": f"{student['first_name']} {student['last_name']}",
            "company": student["company"],
            "date": start_dt.strftime("%m/%d/%Y"),
            "blocks": float(l["blocks"]) if l["blocks"] is not None else None,
            "status": l["status"],
            "charged": bool(l["charged"]),
        })

    return {
        "ok": True,
        "rows": rows
    }

@app.post("/lessons/flat/sync")
def sync_lessons_flat(
    payload: dict,
    x_api_key: str | None = Header(default=None)
):
    require_internal_key(x_api_key)
    sb = get_supabase()

    rows = payload.get("lessons", [])
    updated = 0
    errors = []

    for r in rows:
        lesson_id = r.get("lesson_id")
        if not lesson_id:
            continue

        try:
            update_fields = {
                "status": r.get("status"),
                "charged": r.get("charged"),
            }

            if "blocks" in r and r["blocks"] is not None:
                update_fields["blocks"] = r["blocks"]

            sb.table("lessons") \
              .update(update_fields) \
              .eq("id", lesson_id) \
              .execute()

            updated += 1

        except Exception as e:
            errors.append(f"{lesson_id}: {str(e)}")

    return {
        "ok": True,
        "updated": updated,
        "errors": errors,
    }

@app.get("/calendar/events/all")
def list_all_calendar_events(
    calendar_id: str | None = None,
    x_api_key: str | None = Header(default=None),
):
    require_internal_key(x_api_key)
    sb = get_supabase()

    query = (
        sb.table("calendar_events")
        .select(
            "id, calendar_id, html_link, created, updated, summary, "
            "start_datetime, start_timezone, end_datetime, end_timezone, "
            "ical_uid, deleted, valid_event"
        )
        .order("start_datetime", desc=False)
    )

    # Optional filter by calendar_id
    if calendar_id:
        query = query.eq("calendar_id", calendar_id)

    resp = query.execute()

    return {
        "ok": True,
        "rows": resp.data or [],
    }

@app.post("/student-adjustments/sync")
def sync_student_adjustments(
    payload: dict,
    x_api_key: str | None = Header(default=None),
):
    require_internal_key(x_api_key)
    sb = get_supabase()

    adjustments = payload.get("adjustments", [])
    if not adjustments:
        return {"ok": True, "inserted": 0}

    inserted = 0
    errors = []

    ALLOWED_TYPES = {
        "Registration Fee",
        "$100 Credit",
        "Refund",
        "Partially Charged",
        "registration_fee",
        "credit_100"
    }

    for a in adjustments:
        try:
            adj_type = a.get("adjustment_type")
            if adj_type not in ALLOWED_TYPES:
                raise ValueError(f"Invalid adjustment_type: {adj_type}")

            record = {
                "student_id": a["student_id"].strip().lower(),
                "adjustment_type": adj_type,
                "amount_cents": int(a["amount_cents"]),
                "applied_year": int(a["applied_year"]),
                "applied_period": int(a["applied_period"]),
                "company": a["company"],
                "notes": a.get("notes"),
            }

            sb.table("student_adjustments").upsert(record, on_conflict="student_id,adjustment_type").execute()
            inserted += 1

        except Exception as e:
            errors.append(f"{a.get('student_id')}: {str(e)}")

    return {
        "ok": True,
        "inserted": inserted,
        "errors": errors,
    }

@app.post("/billing/mark-charged")
def mark_billing_charged(
    payload: dict,
    x_api_key: str | None = Header(default=None),
):
    require_internal_key(x_api_key)
    sb = get_supabase()

    rows = payload.get("rows", [])
    if not rows:
        return {"ok": True, "updated_lessons": 0}

    # Load students
    students = {
        s["student_id"]: s
        for s in sb.table("students")
        .select("student_id, company")
        .execute()
        .data
    }

    # Load lessons
    lessons = (
        sb.table("lessons")
        .select("id, student_id, start_time, charged")
        .execute()
        .data
    )

    updated = 0
    errors = []

    for r in rows:
        try:
            sid = r["student_id"]
            year = int(r["year"])
            period = int(r["period"])

            student = students.get(sid)
            if not student:
                continue

            company = student["company"]

            for l in lessons:
                if l["student_id"] != sid:
                    continue

                start_dt = parse_ts(l["start_time"])
                if not start_dt:
                    continue

                lesson_period = billing_period(start_dt, company)
                lesson_year, lesson_period_num = lesson_period.split("-")

                if (
                    int(lesson_year) == year
                    and int(lesson_period_num) == period
                    and not l["charged"]
                ):
                    sb.table("lessons") \
                      .update({"charged": True, "status": "charged"}) \
                      .eq("id", l["id"]) \
                      .execute()

                    updated += 1

        except Exception as e:
            errors.append(f"{r}: {str(e)}")

    return {
        "ok": True,
        "updated_lessons": updated,
        "errors": errors,
    }
