"""Own-formula Strain score — Banister TRIMP → Borg log mapping.

Implements research doc §1:

    TRIMP_per_minute = ΔHRr × (a · e^(b · ΔHRr))
    ΔHRr             = (HR_avg − HR_rest) / (HR_max − HR_rest)
    a, b             = 0.64, 1.92 (males); 0.86, 1.67 (females)

    Strain (0-21)    = min(21, 21 × log1p(TRIMP_total) / log1p(trimp_at_21))

`trimp_at_21` is calibrated per user against their WHOOP strain history.

Caveat: ideally TRIMP integrates per-second HR over the wake period only. We
don't have per-second HR (openwhoop's db.sqlite is empty — see PROGRESS.md), so
this module uses WHOOP cycle aggregates (`average_heart_rate × duration`) as a
coarse proxy. The cycle-average HR includes sleep, which biases TRIMP low.
The calibration absorbs that systematic offset. Real per-second TRIMP comes once
`download-history` is rewritten in bleak — see dashboard/live_hr.py for the pattern.

This module is additive — does NOT replace `scoring.day_strain` or `whoop_db.daily_strain`.
"""

from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

from own_recovery import DB_PATH  # reuse the same WHOOP API DB path

# Banister coefficients
BANISTER_A_MALE = 0.64
BANISTER_B_MALE = 1.92
BANISTER_A_FEMALE = 0.86
BANISTER_B_FEMALE = 1.67

# Personal defaults — overrideable per call (eventually read from settings.json)
DEFAULT_HR_MAX = 213       # autodetected from cycles.max_heart_rate in this session
DEFAULT_HR_REST = 52       # autodetected from latest recovery
DEFAULT_SEX = "male"

# Default trimp_at_21 — gets recalibrated via calibrate_trimp_at_21().
# 2000 is a starting guess (research doc suggests 350 for per-workout, but here
# we're computing whole-cycle TRIMP which is much larger).
DEFAULT_TRIMP_AT_21 = 2000.0


# ---------- input loading ----------------------------------------------------


def load_strain_inputs(db_path: Path | str = DB_PATH) -> pd.DataFrame:
    """Pull a DataFrame of cycle aggregates suitable for TRIMP computation.

    Columns: start, end, duration_min, avg_hr, max_hr, whoop_strain, kilojoule.
    Indexed by the date of `start`.
    """
    p = Path(db_path)
    if not p.exists():
        raise FileNotFoundError(f"whoop_api_data.sqlite not found at {p}")
    conn = sqlite3.connect(str(p))
    df = pd.read_sql_query(
        """
        SELECT id, start, end,
               average_heart_rate AS avg_hr,
               max_heart_rate AS max_hr,
               strain AS whoop_strain,
               kilojoule
        FROM cycles
        WHERE strain IS NOT NULL
          AND average_heart_rate IS NOT NULL
          AND max_heart_rate IS NOT NULL
          AND end IS NOT NULL
        ORDER BY start ASC
        """,
        conn,
    )
    conn.close()
    df["start"] = pd.to_datetime(df["start"])
    df["end"] = pd.to_datetime(df["end"])
    df["duration_min"] = (df["end"] - df["start"]).dt.total_seconds() / 60.0
    df["date"] = df["start"].dt.date
    # Keep one cycle per date — the one that started latest (WHOOP convention)
    df = df.drop_duplicates(subset=["date"], keep="last").set_index("date").sort_index()
    return df


# ---------- TRIMP computation ------------------------------------------------


def trimp_from_aggregate(avg_hr: float, duration_min: float,
                        hr_rest: float = DEFAULT_HR_REST,
                        hr_max: float = DEFAULT_HR_MAX,
                        sex: str = DEFAULT_SEX) -> float:
    """Banister TRIMP from a single (avg_hr, duration) aggregate.

    Returns 0 when the inputs are missing or non-positive.
    """
    if avg_hr is None or duration_min is None:
        return 0.0
    if math.isnan(avg_hr) or math.isnan(duration_min):
        return 0.0
    if duration_min <= 0 or hr_max <= hr_rest:
        return 0.0

    delta = max(0.0, (avg_hr - hr_rest) / (hr_max - hr_rest))
    a = BANISTER_A_FEMALE if sex == "female" else BANISTER_A_MALE
    b = BANISTER_B_FEMALE if sex == "female" else BANISTER_B_MALE
    return float(duration_min * delta * a * math.exp(b * delta))


def strain_from_trimp(trimp: float, trimp_at_21: float = DEFAULT_TRIMP_AT_21) -> float:
    """Map a TRIMP value to a 0-21 Borg-scale strain via bounded log curve."""
    if trimp <= 0 or trimp_at_21 <= 0:
        return 0.0
    return float(min(21.0, 21.0 * math.log1p(trimp) / math.log1p(trimp_at_21)))


# ---------- pipeline + calibration -------------------------------------------


def compute_own_strain(df: pd.DataFrame,
                       hr_rest: float = DEFAULT_HR_REST,
                       hr_max: float = DEFAULT_HR_MAX,
                       sex: str = DEFAULT_SEX,
                       trimp_at_21: float = DEFAULT_TRIMP_AT_21) -> pd.DataFrame:
    """Add trimp + own_strain columns to the cycles DataFrame."""
    df = df.copy()
    trimps: list[float] = []
    for _, row in df.iterrows():
        trimps.append(trimp_from_aggregate(
            row["avg_hr"], row["duration_min"], hr_rest=hr_rest, hr_max=hr_max, sex=sex,
        ))
    df["trimp"] = trimps
    df["own_strain"] = [strain_from_trimp(t, trimp_at_21) for t in trimps]
    return df


def calibrate_trimp_at_21(df: pd.DataFrame, hr_rest: float = DEFAULT_HR_REST,
                          hr_max: float = DEFAULT_HR_MAX,
                          sex: str = DEFAULT_SEX) -> float:
    """Find the trimp_at_21 that minimizes MAE on the user's WHOOP strain history.

    Closed-form per-row: from strain = 21·log1p(trimp)/log1p(T*) we get
    log1p(T*) = 21·log1p(trimp) / strain. The median across rows where strain
    is meaningfully positive is a robust calibration.

    Then refine with a 1-D grid around that median to minimize MAE.
    """
    df_local = compute_own_strain(df, hr_rest=hr_rest, hr_max=hr_max, sex=sex,
                                  trimp_at_21=DEFAULT_TRIMP_AT_21)
    rows = df_local[(df_local["whoop_strain"] > 2.0) & (df_local["trimp"] > 0)]
    if rows.empty:
        return DEFAULT_TRIMP_AT_21

    # Per-row implied trimp_at_21
    implied = np.expm1(21.0 * np.log1p(rows["trimp"].to_numpy()) / rows["whoop_strain"].to_numpy())
    seed = float(np.median(implied))

    # 1-D grid refine for minimum MAE
    best_t = seed
    best_mae = float("inf")
    for t in np.linspace(max(50.0, seed * 0.4), seed * 2.0, 121):
        strains = np.array([strain_from_trimp(tr, t) for tr in rows["trimp"].to_numpy()])
        diff = strains - rows["whoop_strain"].to_numpy()
        mae = float(np.mean(np.abs(diff)))
        if mae < best_mae:
            best_mae = mae
            best_t = float(t)
    return best_t


# ---------- backtest ---------------------------------------------------------


@dataclass
class StrainBacktestResult:
    n: int
    mae: Optional[float]
    rmse: Optional[float]
    pearson_r: Optional[float]
    bias: Optional[float]
    trimp_at_21: float
    rows: list

    def summary(self) -> dict:
        return {
            "n": self.n, "mae": self.mae, "rmse": self.rmse,
            "pearson_r": self.pearson_r, "bias": self.bias,
            "trimp_at_21": self.trimp_at_21,
        }


def backtest(df: Optional[pd.DataFrame] = None,
             hr_rest: float = DEFAULT_HR_REST,
             hr_max: float = DEFAULT_HR_MAX,
             sex: str = DEFAULT_SEX) -> StrainBacktestResult:
    """Calibrate trimp_at_21, then score every cycle and compare to WHOOP's strain."""
    if df is None:
        df = load_strain_inputs()
    t_star = calibrate_trimp_at_21(df, hr_rest=hr_rest, hr_max=hr_max, sex=sex)
    df = compute_own_strain(df, hr_rest=hr_rest, hr_max=hr_max, sex=sex,
                            trimp_at_21=t_star)
    valid = df.dropna(subset=["whoop_strain", "own_strain"])
    own = valid["own_strain"].to_numpy()
    wh = valid["whoop_strain"].to_numpy()
    diff = own - wh
    mae = float(np.mean(np.abs(diff))) if len(diff) else None
    rmse = float(np.sqrt(np.mean(diff ** 2))) if len(diff) else None
    bias = float(np.mean(diff)) if len(diff) else None
    r = float(np.corrcoef(own, wh)[0, 1]) if len(diff) > 1 and own.std() > 0 else None
    rows = [
        {"date": d.isoformat() if hasattr(d, "isoformat") else str(d),
         "duration_min": float(row["duration_min"]),
         "avg_hr": float(row["avg_hr"]),
         "max_hr": float(row["max_hr"]),
         "trimp": float(row["trimp"]),
         "own_strain": float(row["own_strain"]),
         "whoop_strain": float(row["whoop_strain"]),
         "diff": float(row["own_strain"]) - float(row["whoop_strain"])}
        for d, row in valid.iterrows()
    ]
    return StrainBacktestResult(
        n=len(valid), mae=mae, rmse=rmse, pearson_r=r, bias=bias,
        trimp_at_21=t_star, rows=rows,
    )


def latest_score(df: Optional[pd.DataFrame] = None,
                 hr_rest: float = DEFAULT_HR_REST,
                 hr_max: float = DEFAULT_HR_MAX,
                 sex: str = DEFAULT_SEX) -> Optional[dict]:
    """Latest cycle's own-strain + WHOOP strain side-by-side."""
    if df is None:
        df = load_strain_inputs()
    if df.empty:
        return None
    t_star = calibrate_trimp_at_21(df, hr_rest=hr_rest, hr_max=hr_max, sex=sex)
    df = compute_own_strain(df, hr_rest=hr_rest, hr_max=hr_max, sex=sex,
                            trimp_at_21=t_star)
    row = df.iloc[-1]
    d = df.index[-1]
    return {
        "date": d.isoformat() if hasattr(d, "isoformat") else str(d),
        "own_strain": round(float(row["own_strain"]), 1),
        "whoop_strain": round(float(row["whoop_strain"]), 1),
        "trimp": round(float(row["trimp"]), 1),
        "avg_hr": float(row["avg_hr"]),
        "max_hr": float(row["max_hr"]),
        "duration_min": float(row["duration_min"]),
        "trimp_at_21": round(t_star, 1),
    }
