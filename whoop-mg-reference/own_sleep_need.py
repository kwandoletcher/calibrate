"""Own Sleep Need formula — research doc §3.

WHOOP's API exposes `score.sleep_needed` as a 4-component sum:

    sleep_need = baseline + sleep_debt + recent_strain + recent_nap_credit
                   (nap credit is negative -> naps reduce need)

This module pulls those components straight from `whoop_api_data.sqlite.sleep.raw`
(JSON), sums them per the research-doc spec, and computes a Sleep Performance:

    sleep_performance = actual_sleep / sleep_need * 100      (capped at 100)

then backtests against WHOOP's published `sleep_performance_percentage`.

Worth knowing — initial inspection of two days suggests the verbatim sum doesn't
exactly reproduce WHOOP's published SP. Empirically, WHOOP's SP appears closer to
`actual_sleep / (baseline + recent_strain)` (i.e., sleep_debt excluded from the
denominator). The backtest will quantify the discrepancy across 800+ nights so
you can see whether the research-doc formula or the "no-debt" variant is closer.

This module is additive — does not replace Recovery, Strain, or any existing
scoring.
"""

from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

from own_recovery import DB_PATH


# --- input loading -----------------------------------------------------------


_LOAD_QUERY = """
    SELECT
        substr(end, 1, 10) AS date,
        end AS end_ts,
        json_extract(raw, '$.score.sleep_needed.baseline_milli')              AS baseline_milli,
        json_extract(raw, '$.score.sleep_needed.need_from_sleep_debt_milli')  AS debt_milli,
        json_extract(raw, '$.score.sleep_needed.need_from_recent_strain_milli') AS strain_milli,
        json_extract(raw, '$.score.sleep_needed.need_from_recent_nap_milli')  AS nap_milli,
        json_extract(raw, '$.score.stage_summary.total_in_bed_time_milli')    AS in_bed_milli,
        json_extract(raw, '$.score.stage_summary.total_awake_time_milli')     AS awake_milli,
        sleep_performance_percentage AS whoop_sp,
        sleep_efficiency_percentage  AS whoop_eff
    FROM sleep
    WHERE score_state = 'SCORED'
      AND sleep_performance_percentage IS NOT NULL
      AND raw IS NOT NULL
      AND json_extract(raw, '$.nap') = 0
      AND json_extract(raw, '$.score.sleep_needed.baseline_milli') IS NOT NULL
    ORDER BY end ASC
"""


def load_inputs(db_path: Path | str = DB_PATH) -> pd.DataFrame:
    """Pull a date-indexed DataFrame of sleep need components + WHOOP's published SP.

    Filters: SCORED only, non-nap, has all 4 need components. Dedupes by date
    keeping the latest sleep that ended on that date.

    Columns: end_ts, baseline_milli, debt_milli, strain_milli, nap_milli,
             in_bed_milli, awake_milli, actual_sleep_milli,
             whoop_sp, whoop_eff.
    """
    p = Path(db_path)
    if not p.exists():
        raise FileNotFoundError(f"whoop_api_data.sqlite not found at {p}")
    conn = sqlite3.connect(str(p))
    df = pd.read_sql_query(_LOAD_QUERY, conn)
    conn.close()
    df["date"] = pd.to_datetime(df["date"]).dt.date
    df["actual_sleep_milli"] = df["in_bed_milli"] - df["awake_milli"]
    df = df.drop_duplicates(subset=["date"], keep="last").set_index("date").sort_index()
    return df


# --- score formula -----------------------------------------------------------


def compute_sleep_need(df: pd.DataFrame) -> pd.DataFrame:
    """Add sleep_need_milli + own_sp_verbatim + own_sp_no_debt columns.

    own_sp_verbatim : SP per research doc §3 formula
                       = actual / (baseline + debt + strain + nap)
    own_sp_no_debt  : SP variant that empirically matches WHOOP more closely
                       = actual / (baseline + strain + nap)
                       (sleep_debt excluded from denominator — Whoop appears to
                        treat debt as informational, not as need-tonight)
    """
    df = df.copy()
    df["sleep_need_milli"] = (
        df["baseline_milli"] + df["debt_milli"] + df["strain_milli"] + df["nap_milli"]
    )
    df["sleep_need_no_debt_milli"] = (
        df["baseline_milli"] + df["strain_milli"] + df["nap_milli"]
    )

    df["own_sp_verbatim"] = (
        100.0 * df["actual_sleep_milli"] / df["sleep_need_milli"]
    ).clip(0, 100)
    df["own_sp_no_debt"] = (
        100.0 * df["actual_sleep_milli"] / df["sleep_need_no_debt_milli"]
    ).clip(0, 100)
    # Quality features used by walk-forward calibration (defined here so callers
    # can pass the same DataFrame straight to compute_sleep_need_calibrated).
    df["awake_h"] = df["awake_milli"].astype(float) / 3_600_000.0
    df["efficiency"] = df["whoop_eff"]
    return df


# --- walk-forward calibration ------------------------------------------------
#
# Why this exists: WHOOP changed their Sleep Performance formula in mid-2025.
# Rolling 90-day MAE of the verbatim recipe was 0.20 (essentially perfect)
# through April 2025, then jumped to 8-14 pp afterward. They started applying
# an unpublished quality penalty correlated with `awake_h` and `efficiency`.
#
# A 60-day rolling OLS fit of the residual on those two features drops
# walk-forward MAE from ~6.0 to ~3.7. We keep the verbatim formula as the
# structural backbone (it's correct in spirit) and add a recent-history
# calibration layer to track WHOOP's drift.

CALIB_WINDOW = 60
CALIB_FEATURES = ("efficiency", "awake_h")


def compute_sleep_need_calibrated(df: pd.DataFrame,
                                  window: int = CALIB_WINDOW) -> pd.DataFrame:
    """Add own_sp_calibrated using walk-forward residual correction.

    For each row at index i, fits `whoop_sp - own_sp_verbatim ~ efficiency + awake_h
    + bias` on the prior `window` rows, applies to row i. Captures WHOOP's
    post-mid-2025 algorithm changes that the verbatim formula misses.

    Rows with insufficient prior history (first `window` rows) get NaN; the
    backtest filters those out. For "today" via `latest_score`, the prior window
    will typically be full unless the user has < 60 nights of history.
    """
    df = df.copy()
    if "own_sp_verbatim" not in df.columns:
        df = compute_sleep_need(df)
    df["residual"] = df["whoop_sp"] - df["own_sp_verbatim"]

    feats = list(CALIB_FEATURES)
    n = len(df)
    out = np.full(n, np.nan)
    for i in range(window, n):
        hist = df.iloc[i - window: i]
        Xtr = hist[feats].fillna(0).to_numpy(dtype=float)
        Xtr = np.column_stack([Xtr, np.ones(len(Xtr))])
        ytr = hist["residual"].to_numpy(dtype=float)
        if np.isnan(ytr).any():
            continue
        coefs, *_ = np.linalg.lstsq(Xtr, ytr, rcond=None)
        x_te = df[feats].iloc[i].fillna(0).to_numpy(dtype=float)
        x_te = np.append(x_te, 1.0)
        pred = float(df["own_sp_verbatim"].iloc[i] + x_te @ coefs)
        out[i] = max(0.0, min(100.0, pred))
    df["own_sp_calibrated"] = out
    df = df.drop(columns=["residual"], errors="ignore")
    return df


# --- backtest ----------------------------------------------------------------


@dataclass
class SleepNeedBacktest:
    n: int
    variant: str               # "verbatim" or "no_debt"
    mae: Optional[float]
    rmse: Optional[float]
    pearson_r: Optional[float]
    bias: Optional[float]
    rows: list                  # [{date, baseline_h, debt_h, strain_h, nap_h,
                                #   need_h, actual_h, own_sp, whoop_sp, diff}, ...]

    def summary(self) -> dict:
        return {
            "n": self.n, "variant": self.variant,
            "mae": self.mae, "rmse": self.rmse,
            "pearson_r": self.pearson_r, "bias": self.bias,
        }


def _ms_to_h(ms: float) -> float:
    return float(ms) / 3_600_000.0


def backtest(variant: str = "calibrated", df: Optional[pd.DataFrame] = None,
             window: int = CALIB_WINDOW) -> SleepNeedBacktest:
    """Compare own Sleep Performance against WHOOP's.

    variant in {verbatim, no_debt, calibrated}. Default is `calibrated` —
    a 60-day walk-forward residual correction over the verbatim formula.
    See compute_sleep_need_calibrated for why.
    """
    if df is None:
        df = load_inputs()
    df = compute_sleep_need(df)
    if variant == "calibrated":
        df = compute_sleep_need_calibrated(df, window=window)
        col = "own_sp_calibrated"
    elif variant == "verbatim":
        col = "own_sp_verbatim"
    elif variant == "no_debt":
        col = "own_sp_no_debt"
    else:
        raise ValueError(f"unknown variant: {variant!r}")
    valid = df.dropna(subset=[col, "whoop_sp"]).copy()
    if len(valid) < 2:
        return SleepNeedBacktest(n=len(valid), variant=variant,
                                 mae=None, rmse=None, pearson_r=None, bias=None, rows=[])
    own = valid[col].astype(float).to_numpy()
    wh = valid["whoop_sp"].astype(float).to_numpy()
    diff = own - wh
    mae = float(np.mean(np.abs(diff)))
    rmse = float(np.sqrt(np.mean(diff ** 2)))
    bias = float(np.mean(diff))
    r = float(np.corrcoef(own, wh)[0, 1]) if own.std() > 0 and wh.std() > 0 else None

    rows = []
    for d, row in valid.iterrows():
        rows.append({
            "date": d.isoformat() if hasattr(d, "isoformat") else str(d),
            "baseline_h": round(_ms_to_h(row["baseline_milli"]), 2),
            "debt_h": round(_ms_to_h(row["debt_milli"]), 2),
            "strain_h": round(_ms_to_h(row["strain_milli"]), 2),
            "nap_h": round(_ms_to_h(row["nap_milli"]), 2),
            "need_h": round(_ms_to_h(row["sleep_need_milli"]), 2),
            "need_no_debt_h": round(_ms_to_h(row["sleep_need_no_debt_milli"]), 2),
            "actual_h": round(_ms_to_h(row["actual_sleep_milli"]), 2),
            "own_sp": round(float(row[col]), 1),
            "own_sp_verbatim": round(float(row["own_sp_verbatim"]), 1),
            "whoop_sp": round(float(row["whoop_sp"]), 1),
            "diff": round(float(row[col]) - float(row["whoop_sp"]), 1),
        })

    return SleepNeedBacktest(
        n=len(valid), variant=variant, mae=mae, rmse=rmse,
        pearson_r=r, bias=bias, rows=rows,
    )


# --- latest day entry point --------------------------------------------------


def latest_score(df: Optional[pd.DataFrame] = None,
                 window: int = CALIB_WINDOW) -> Optional[dict]:
    """Latest night's sleep need breakdown + all SP variants side-by-side with WHOOP.

    Returns the calibrated SP as the primary `own_sp`. Verbatim is exposed
    as `own_sp_verbatim` for transparency / comparison.
    """
    if df is None:
        df = load_inputs()
    df = compute_sleep_need(df)
    df = compute_sleep_need_calibrated(df, window=window)
    if df.empty:
        return None
    d = df.index[-1]
    row = df.iloc[-1]
    own_sp = row["own_sp_calibrated"]
    if pd.isna(own_sp):
        # Not enough history for calibration — fall back to verbatim.
        own_sp = row["own_sp_verbatim"]
        primary_kind = "verbatim (insufficient history for calibration)"
    else:
        primary_kind = "calibrated"
    return {
        "date": d.isoformat() if hasattr(d, "isoformat") else str(d),
        "components_h": {
            "baseline": round(_ms_to_h(row["baseline_milli"]), 2),
            "sleep_debt": round(_ms_to_h(row["debt_milli"]), 2),
            "recent_strain": round(_ms_to_h(row["strain_milli"]), 2),
            "recent_naps": round(_ms_to_h(row["nap_milli"]), 2),
        },
        "sleep_need_h": round(_ms_to_h(row["sleep_need_milli"]), 2),
        "sleep_need_no_debt_h": round(_ms_to_h(row["sleep_need_no_debt_milli"]), 2),
        "actual_sleep_h": round(_ms_to_h(row["actual_sleep_milli"]), 2),
        "own_sp": round(float(own_sp), 1),
        "own_sp_kind": primary_kind,
        "own_sp_verbatim": round(float(row["own_sp_verbatim"]), 1),
        "own_sp_no_debt": round(float(row["own_sp_no_debt"]), 1),
        "whoop_sp": round(float(row["whoop_sp"]), 1),
    }
