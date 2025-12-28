import httpx
from urllib.parse import quote
from datetime import datetime, timedelta, timezone

BASE_URL = "https://www.googleapis.com/calendar/v3"

async def fetch_events(access_token, calendar_id, sync_token=None):
    headers = {
        "Authorization": f"Bearer {access_token}"
    }

    one_year_ago = datetime.now(timezone.utc) - timedelta(days=365)

    params = {
        "singleEvents": True,
        "showDeleted": True,
        "maxResults": 2500,
        "timeMin": one_year_ago.isoformat(),  # RFC3339
    }

    if sync_token:
        # IMPORTANT: timeMin must NOT be sent with syncToken
        params.pop("timeMin", None)
        params["syncToken"] = sync_token

    encoded_calendar_id = quote(calendar_id, safe="")

    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.get(
            f"{BASE_URL}/calendars/{encoded_calendar_id}/events",
            headers=headers,
            params=params,
        )
        resp.raise_for_status()
        return resp.json()
    
SYNC_MARKER = "[Synced at"

async def mark_event_as_synced(
    access_token: str,
    calendar_id: str,
    event: dict,
):
    """
    Marks event as synced
    """
    event_id = event["id"]
    description = event.get("description") or ""

    # Avoid re-adding marker
    if SYNC_MARKER in description:
        return

    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    new_note = f"\n\n[Synced at {ts}]"

    payload = {
        "description": description + new_note
    }

    url = (
        f"https://www.googleapis.com/calendar/v3/calendars/"
        f"{calendar_id}/events/{event_id}"
    )

    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }

    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.patch(url, headers=headers, json=payload)
        r.raise_for_status()