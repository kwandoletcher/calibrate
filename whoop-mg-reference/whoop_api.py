"""Official WHOOP developer API client.

Use this to backfill years of recovery/sleep/strain/workout history from your
existing WHOOP account. Requires you to register an app at
https://developer.whoop.com and supply CLIENT_ID + CLIENT_SECRET in .env.

This is optional. The dashboard works without it on local openwhoop data alone.
"""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx

AUTH_BASE = "https://api.prod.whoop.com/oauth/oauth2/auth"
TOKEN_URL = "https://api.prod.whoop.com/oauth/oauth2/token"
API_BASE = "https://api.prod.whoop.com/developer/v2"

SCOPE = " ".join(
    [
        "read:recovery",
        "read:cycles",
        "read:sleep",
        "read:workout",
        "read:profile",
        "read:body_measurement",
        "offline",
    ]
)

TOKEN_FILE = Path(__file__).parent / "whoop_api_tokens.json"
WHOOP_DB = Path(__file__).parent / "whoop_api_data.sqlite"


@dataclass
class TokenSet:
    access_token: str
    refresh_token: str
    expires_at: datetime
    raw: dict = field(default_factory=dict)

    def is_expired(self) -> bool:
        return datetime.now(timezone.utc) >= self.expires_at - timedelta(seconds=30)

    @classmethod
    def from_response(cls, data: dict) -> "TokenSet":
        expires_in = int(data.get("expires_in", 3600))
        return cls(
            access_token=data["access_token"],
            refresh_token=data.get("refresh_token", ""),
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=expires_in),
            raw=data,
        )

    def to_disk(self, path: Path = TOKEN_FILE) -> None:
        path.write_text(
            json.dumps(
                {
                    "access_token": self.access_token,
                    "refresh_token": self.refresh_token,
                    "expires_at": self.expires_at.isoformat(),
                },
                indent=2,
            )
        )

    @classmethod
    def from_disk(cls, path: Path = TOKEN_FILE) -> "TokenSet | None":
        if not path.exists():
            return None
        raw = json.loads(path.read_text())
        return cls(
            access_token=raw["access_token"],
            refresh_token=raw["refresh_token"],
            expires_at=datetime.fromisoformat(raw["expires_at"]),
            raw=raw,
        )


def _creds() -> tuple[str | None, str | None, str]:
    return (
        os.environ.get("WHOOP_CLIENT_ID"),
        os.environ.get("WHOOP_CLIENT_SECRET"),
        os.environ.get("WHOOP_REDIRECT_URI", "http://localhost:8000/whoop/callback"),
    )


def is_configured() -> bool:
    cid, cs, _ = _creds()
    return bool(cid and cs)


def is_authorized() -> bool:
    """True if an OAuth token set is on disk (refresh path is automatic from there)."""
    return TOKEN_FILE.exists()


def build_authorize_url(state: str | None = None) -> tuple[str, str]:
    cid, _, redirect = _creds()
    if not cid:
        raise RuntimeError("WHOOP_CLIENT_ID not set")
    state = state or secrets.token_urlsafe(24)
    params = {
        "response_type": "code",
        "client_id": cid,
        "redirect_uri": redirect,
        "scope": SCOPE,
        "state": state,
    }
    return f"{AUTH_BASE}?{urlencode(params)}", state


async def exchange_code(code: str) -> TokenSet:
    cid, cs, redirect = _creds()
    if not (cid and cs):
        raise RuntimeError("WHOOP_CLIENT_ID/SECRET not set")
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(
            TOKEN_URL,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect,
                "client_id": cid,
                "client_secret": cs,
            },
        )
        resp.raise_for_status()
        return TokenSet.from_response(resp.json())


async def refresh(tokens: TokenSet) -> TokenSet:
    cid, cs, _ = _creds()
    if not (cid and cs):
        raise RuntimeError("WHOOP_CLIENT_ID/SECRET not set")
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(
            TOKEN_URL,
            data={
                "grant_type": "refresh_token",
                "refresh_token": tokens.refresh_token,
                "client_id": cid,
                "client_secret": cs,
                "scope": SCOPE,
            },
        )
        resp.raise_for_status()
        new = TokenSet.from_response(resp.json())
        if not new.refresh_token:
            new.refresh_token = tokens.refresh_token
        return new


async def _ensure_valid_tokens() -> TokenSet:
    t = TokenSet.from_disk()
    if t is None:
        raise RuntimeError(
            "Not authorized. Visit /whoop/connect in the dashboard to authorize."
        )
    if t.is_expired():
        t = await refresh(t)
        t.to_disk()
    return t


async def _get(path: str, params: dict | None = None) -> dict:
    tokens = await _ensure_valid_tokens()
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.get(
            f"{API_BASE}{path}",
            params=params or {},
            headers={"Authorization": f"Bearer {tokens.access_token}"},
        )
        resp.raise_for_status()
        return resp.json()


def _ensure_db() -> sqlite3.Connection:
    conn = sqlite3.connect(str(WHOOP_DB))
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS recovery (
            id TEXT PRIMARY KEY,
            cycle_id INTEGER,
            sleep_id TEXT,
            created_at TEXT,
            score_state TEXT,
            recovery_score REAL,
            resting_heart_rate REAL,
            hrv_rmssd_milli REAL,
            spo2_percentage REAL,
            skin_temp_celsius REAL,
            raw TEXT
        );
        CREATE TABLE IF NOT EXISTS cycles (
            id INTEGER PRIMARY KEY,
            start TEXT,
            end TEXT,
            score_state TEXT,
            strain REAL,
            kilojoule REAL,
            average_heart_rate REAL,
            max_heart_rate REAL,
            raw TEXT
        );
        CREATE TABLE IF NOT EXISTS sleep (
            id TEXT PRIMARY KEY,
            start TEXT,
            end TEXT,
            score_state TEXT,
            sleep_performance_percentage REAL,
            sleep_efficiency_percentage REAL,
            sleep_consistency_percentage REAL,
            respiratory_rate REAL,
            raw TEXT
        );
        CREATE TABLE IF NOT EXISTS workouts (
            id TEXT PRIMARY KEY,
            start TEXT,
            end TEXT,
            sport_id INTEGER,
            score_state TEXT,
            strain REAL,
            average_heart_rate REAL,
            max_heart_rate REAL,
            raw TEXT
        );
        """
    )
    conn.row_factory = sqlite3.Row
    return conn


async def _paged(path: str, since: date | None = None) -> list[dict]:
    params: dict[str, Any] = {"limit": 25}
    if since:
        params["start"] = datetime.combine(since, datetime.min.time()).isoformat() + "Z"
    out: list[dict] = []
    while True:
        page = await _get(path, params)
        records = page.get("records") or []
        out.extend(records)
        nxt = page.get("next_token")
        if not nxt:
            break
        params["nextToken"] = nxt
    return out


async def backfill_recovery(since: date | None = None) -> int:
    rows = await _paged("/recovery", since)
    conn = _ensure_db()
    with conn:
        for r in rows:
            score = r.get("score") or {}
            conn.execute(
                """
                INSERT OR REPLACE INTO recovery
                (id, cycle_id, sleep_id, created_at, score_state,
                 recovery_score, resting_heart_rate, hrv_rmssd_milli,
                 spo2_percentage, skin_temp_celsius, raw)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(r.get("sleep_id") or r.get("cycle_id")),
                    r.get("cycle_id"),
                    str(r.get("sleep_id") or ""),
                    r.get("created_at"),
                    r.get("score_state"),
                    score.get("recovery_score"),
                    score.get("resting_heart_rate"),
                    score.get("hrv_rmssd_milli"),
                    score.get("spo2_percentage"),
                    score.get("skin_temp_celsius"),
                    json.dumps(r),
                ),
            )
    return len(rows)


async def backfill_cycles(since: date | None = None) -> int:
    rows = await _paged("/cycle", since)
    conn = _ensure_db()
    with conn:
        for r in rows:
            score = r.get("score") or {}
            conn.execute(
                """
                INSERT OR REPLACE INTO cycles
                (id, start, end, score_state, strain, kilojoule,
                 average_heart_rate, max_heart_rate, raw)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    r.get("id"),
                    r.get("start"),
                    r.get("end"),
                    r.get("score_state"),
                    score.get("strain"),
                    score.get("kilojoule"),
                    score.get("average_heart_rate"),
                    score.get("max_heart_rate"),
                    json.dumps(r),
                ),
            )
    return len(rows)


async def backfill_sleep(since: date | None = None) -> int:
    rows = await _paged("/activity/sleep", since)
    conn = _ensure_db()
    with conn:
        for r in rows:
            score = r.get("score") or {}
            stage_summary = score.get("stage_summary") or {}
            conn.execute(
                """
                INSERT OR REPLACE INTO sleep
                (id, start, end, score_state,
                 sleep_performance_percentage, sleep_efficiency_percentage,
                 sleep_consistency_percentage, respiratory_rate, raw)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    r.get("id"),
                    r.get("start"),
                    r.get("end"),
                    r.get("score_state"),
                    score.get("sleep_performance_percentage"),
                    score.get("sleep_efficiency_percentage"),
                    score.get("sleep_consistency_percentage"),
                    score.get("respiratory_rate"),
                    json.dumps(r),
                ),
            )
    return len(rows)


async def backfill_workouts(since: date | None = None) -> int:
    rows = await _paged("/activity/workout", since)
    conn = _ensure_db()
    with conn:
        for r in rows:
            score = r.get("score") or {}
            conn.execute(
                """
                INSERT OR REPLACE INTO workouts
                (id, start, end, sport_id, score_state, strain,
                 average_heart_rate, max_heart_rate, raw)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    r.get("id"),
                    r.get("start"),
                    r.get("end"),
                    r.get("sport_id"),
                    r.get("score_state"),
                    score.get("strain"),
                    score.get("average_heart_rate"),
                    score.get("max_heart_rate"),
                    json.dumps(r),
                ),
            )
    return len(rows)


async def backfill_all(since: date | None = None) -> dict[str, int]:
    return {
        "recovery": await backfill_recovery(since),
        "cycles": await backfill_cycles(since),
        "sleep": await backfill_sleep(since),
        "workouts": await backfill_workouts(since),
    }


def db_summary() -> dict[str, int]:
    if not WHOOP_DB.exists():
        return {"recovery": 0, "cycles": 0, "sleep": 0, "workouts": 0}
    conn = _ensure_db()
    out = {}
    for table in ("recovery", "cycles", "sleep", "workouts"):
        out[table] = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    conn.close()
    return out
