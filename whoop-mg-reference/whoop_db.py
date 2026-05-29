"""SQLite reader for the WHOOP developer API backfill.

Mirrors `db.py`'s shape but reads from `whoop_api_data.sqlite` (populated by
`whoop_api.py` during OAuth backfill). Used by `scoring.py` as the preferred
baseline source — the 888 days of WHOOP-computed summaries give a much more
stable percentile baseline than the few weeks of raw openwhoop data.
"""

from __future__ import annotations

import os
import sqlite3
from datetime import date
from pathlib import Path

DEFAULT_DB = Path(__file__).parent / "whoop_api_data.sqlite"


def _db_path() -> Path:
    raw = os.environ.get("WHOOP_API_DB")
    if raw:
        return Path(os.path.expandvars(raw))
    return DEFAULT_DB


def _connect() -> sqlite3.Connection | None:
    p = _db_path()
    if not p.exists():
        return None
    conn = sqlite3.connect(str(p))
    conn.row_factory = sqlite3.Row
    return conn


def is_available() -> bool:
    """True if the WHOOP API backfill DB exists and has at least one recovery row."""
    conn = _connect()
    if conn is None:
        return False
    with conn:
        try:
            row = conn.execute("SELECT COUNT(*) AS n FROM recovery").fetchone()
        except sqlite3.OperationalError:
            return False
    return bool(row and row["n"] > 0)


def daily_hrv(day: date) -> float | None:
    """WHOOP-computed HRV (RMSSD, ms) for the recovery created on `day`.

    Returns None if no recovery row exists for that date or if hrv_rmssd_milli
    is null (e.g., score_state == 'PENDING_SCORE' for an incomplete sleep).
    """
    conn = _connect()
    if conn is None:
        return None
    with conn:
        row = conn.execute(
            """
            SELECT hrv_rmssd_milli
            FROM recovery
            WHERE substr(created_at, 1, 10) = ?
              AND hrv_rmssd_milli IS NOT NULL
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (day.isoformat(),),
        ).fetchone()
    return float(row["hrv_rmssd_milli"]) if row else None


def daily_rhr(day: date) -> float | None:
    """WHOOP-computed resting heart rate (bpm) for the recovery created on `day`."""
    conn = _connect()
    if conn is None:
        return None
    with conn:
        row = conn.execute(
            """
            SELECT resting_heart_rate
            FROM recovery
            WHERE substr(created_at, 1, 10) = ?
              AND resting_heart_rate IS NOT NULL
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (day.isoformat(),),
        ).fetchone()
    return float(row["resting_heart_rate"]) if row else None


def daily_strain(day: date) -> float | None:
    """WHOOP-computed strain (0-21 scale) for the cycle containing `day`.

    WHOOP cycles typically start the prior evening, so a strain "for" a given
    calendar day lives in a cycle whose start date is that day OR the prior day.
    Picks the cycle whose start-date matches `day` first, falls back to the
    most recent cycle that started the prior day.
    """
    conn = _connect()
    if conn is None:
        return None
    with conn:
        row = conn.execute(
            """
            SELECT strain
            FROM cycles
            WHERE substr(start, 1, 10) = ?
              AND strain IS NOT NULL
            ORDER BY start DESC
            LIMIT 1
            """,
            (day.isoformat(),),
        ).fetchone()
        if row:
            return float(row["strain"])
        prior = (day.toordinal() - 1)
        from datetime import date as _date
        prior_day = _date.fromordinal(prior)
        row = conn.execute(
            """
            SELECT strain
            FROM cycles
            WHERE substr(start, 1, 10) = ?
              AND strain IS NOT NULL
            ORDER BY start DESC
            LIMIT 1
            """,
            (prior_day.isoformat(),),
        ).fetchone()
    return float(row["strain"]) if row else None


def daily_max_hr(day: date) -> float | None:
    """WHOOP-computed max HR (bpm) from the cycle for `day`. Useful for strain zones."""
    conn = _connect()
    if conn is None:
        return None
    with conn:
        row = conn.execute(
            """
            SELECT max_heart_rate
            FROM cycles
            WHERE substr(start, 1, 10) = ?
              AND max_heart_rate IS NOT NULL
            ORDER BY start DESC
            LIMIT 1
            """,
            (day.isoformat(),),
        ).fetchone()
    return float(row["max_heart_rate"]) if row else None


def data_window() -> tuple[date | None, date | None, int]:
    """Earliest recovery date, latest recovery date, total recovery row count."""
    conn = _connect()
    if conn is None:
        return None, None, 0
    with conn:
        try:
            row = conn.execute(
                """
                SELECT MIN(substr(created_at, 1, 10)) AS first,
                       MAX(substr(created_at, 1, 10)) AS last,
                       COUNT(*) AS n
                FROM recovery
                """
            ).fetchone()
        except sqlite3.OperationalError:
            return None, None, 0
    if not row or row["n"] == 0:
        return None, None, 0
    from datetime import date as _date
    return (
        _date.fromisoformat(row["first"]),
        _date.fromisoformat(row["last"]),
        int(row["n"]),
    )
