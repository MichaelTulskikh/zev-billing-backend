import os
import httpx
from fastapi import APIRouter, Query
from fastapi.responses import RedirectResponse
from app.db import get_supabase

router = APIRouter()

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"

SCOPES = [
    "https://www.googleapis.com/auth/calendar"
]

@router.get("/auth/google/start")
def google_auth_start():
    params = {
        "client_id": os.getenv("GOOGLE_CLIENT_ID"),
        "redirect_uri": os.getenv("GOOGLE_REDIRECT_URI"),
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "consent"
    }
    url = GOOGLE_AUTH_URL + "?" + "&".join(f"{k}={v}" for k, v in params.items())
    return RedirectResponse(url)

@router.get("/auth/google/callback")
async def google_auth_callback(code: str | None = Query(default=None)):
    if not code:
        return {
            "ok": True,
            "message": "No OAuth code provided (probably a refresh). Authorization already completed."
        }

    async with httpx.AsyncClient() as client:
        resp = await client.post(GOOGLE_TOKEN_URL, data={
            "client_id": os.getenv("GOOGLE_CLIENT_ID"),
            "client_secret": os.getenv("GOOGLE_CLIENT_SECRET"),
            "code": code,
            "redirect_uri": os.getenv("GOOGLE_REDIRECT_URI"),
            "grant_type": "authorization_code"
        })
        data = resp.json()

    sb = get_supabase()
    sb.table("google_tokens").upsert({
        "email": os.getenv("GOOGLE_OAUTH_EMAIL"),
        "access_token": data["access_token"],
        "refresh_token": data.get("refresh_token"),
        "token_type": data.get("token_type"),
        "expiry": None
    }).execute()

    return {
        "ok": True,
        "message": "Google Calendar authorized successfully"
    }