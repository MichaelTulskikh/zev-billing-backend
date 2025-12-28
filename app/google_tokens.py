import os
import httpx
from datetime import datetime, timedelta
from app.db import get_supabase

GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"


async def get_valid_access_token() -> str:
    """
    Returns a valid Google access token.
    Automatically refreshes it using the stored refresh token.

    Uses a SINGLE canonical OAuth identity defined by GOOGLE_OAUTH_EMAIL.
    """

    sb = get_supabase()

    oauth_email = os.getenv("GOOGLE_OAUTH_EMAIL")
    if not oauth_email:
        raise RuntimeError("GOOGLE_OAUTH_EMAIL not set in environment")

    # Load stored tokens
    res = (
        sb.table("google_tokens")
        .select("*")
        .eq("email", oauth_email)
        .execute()
    )

    if not res.data:
        raise RuntimeError(
            f"No Google OAuth token found for {oauth_email}. "
            "You must complete /auth/google/start once."
        )

    token_row = res.data[0]

    refresh_token = token_row.get("refresh_token")
    if not refresh_token:
        raise RuntimeError("Stored Google refresh_token is missing")

    # Refresh access token.
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.post(
            GOOGLE_TOKEN_URL,
            data={
                "client_id": os.getenv("GOOGLE_CLIENT_ID"),
                "client_secret": os.getenv("GOOGLE_CLIENT_SECRET"),
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
        )

    if resp.status_code != 200:
        raise RuntimeError(
            f"Google token refresh failed: {resp.status_code} {resp.text}"
        )

    data = resp.json()

    access_token = data["access_token"]
    expires_in = int(data.get("expires_in", 3600))
    expiry = datetime.utcnow() + timedelta(seconds=expires_in)

    # Store updated access token + expiry time
    sb.table("google_tokens").update(
        {
            "access_token": access_token,
            "expiry": expiry.isoformat(),
        }
    ).eq("email", oauth_email).execute()

    return access_token
