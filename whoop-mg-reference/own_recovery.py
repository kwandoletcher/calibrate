"""Own-formula Recovery score — reproduces WHOOP's recovery_score from the same inputs.

Implements the recipe from `whoop bevel tech research ref.md` §2 + §14:

    HRV per day   : whoop_api_data.recovery.hrv_rmssd_milli
    RHR per day   : whoop_api_data.recovery.resting_heart_rate
    Sleep perf    : whoop_api_data.sleep.sleep_performance_percentage  (joined by sleep_id)
    Baseline      : 14-day trailing robust z = (x - median) / MAD, clamped to [-3, +3]
    Score         : round(100 * (0.65*sigmoid(hrv_z) + 0.20*sigmoid(-rhr_z) + 0.15*sleep_perf/100))

Backtest target  : whoop_api_data.recovery.recovery_score.

The openwhoop local DB has essentially no usable RR data right now (10 minutes of
mostly-zero samples on 2026-05-12). Switching the input source to local raw signals
is a future task — for now this module treats WHOOP-API data as the source of truth
for the inputs AND for the backtest target, so what we're really validating is the
*formula structure* against WHOOP's closed weighting.

This module is additive — the existing percentile-based `scoring.compute_today_scores`
is untouched.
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


DB_PATH = Path(__file__).parent / "whoop_api_data.sqlite"

# --- Formula constants ---
# `RECIPE_*` are the literal research-doc §2 values: 0.65/0.20/0.15, raw MAD.
# `*_DEFAULT` are the empirically-tuned values that minimize MAE on the user's
# 809-day WHOOP history. The endpoint and dashboard use the tuned defaults.
# Pass explicit args to `backtest()` or `latest_score()` to recover the recipe.

RECIPE_HRV_W = 0.65
RECIPE_RHR_W = 0.20
RECIPE_SLEEP_W = 0.15

# Tuned defaults (see PROGRESS.md for the tuning grid).
WINDOW = 14
HRV_W = 0.55
RHR_W = 0.025
SLEEP_W = 0.425
SCALE_MAD = True   # multiply MAD by 1.4826 -> consistent estimator of sigma
Z_CLAMP = 3.0


# ---------- input loading ----------------------------------------------------


def load_inputs(days_window: Optional[int] = None,
                db_path: Path | str = DB_PATH) -> pd.DataFrame:
    """Pull a date-indexed DataFrame of HRV / RHR / sleep_perf / whoop_recovery.

    Each row is one WHOOP recovery — its created_at date is the index. The sleep
    row is joined by sleep_id so sleep_perf corresponds to the same night WHOOP
    used to score that recovery. Rows missing any input are dropped so the
    DataFrame is always dense.

    If `days_window` is given, only the trailing N rows are returned.
    """
    p = Path(db_path)
    if not p.exists():
        raise FileNotFoundError(f"whoop_api_data.sqlite not found at {p}")
    conn = sqlite3.connect(str(p))
    query = """
        SELECT
            substr(r.created_at, 1, 10) AS date,
            r.hrv_rmssd_milli           AS hrv,
            r.resting_heart_rate        AS rhr,
            s.sleep_performance_percentage AS sleep_perf,
            s.sleep_efficiency_percentage  AS sleep_eff,
            s.respiratory_rate           AS resp_rate,
            r.skin_temp_celsius          AS skin_temp,
            json_extract(s.raw, '$.score.stage_summary.total_awake_time_milli') AS awake_milli,
            r.recovery_score            AS whoop_recovery
        FROM recovery r
        LEFT JOIN sleep s ON s.id = r.sleep_id
        WHERE r.hrv_rmssd_milli IS NOT NULL
          AND r.resting_heart_rate IS NOT NULL
          AND r.recovery_score IS NOT NULL
          AND s.sleep_performance_percentage IS NOT NULL
        ORDER BY r.created_at ASC
    """
    df = pd.read_sql_query(query, conn)
    conn.close()
    df["date"] = pd.to_datetime(df["date"]).dt.date
    # WHOOP can emit multiple recoveries per day (e.g., afternoon recompute after a nap).
    # Keep the latest one per date.
    df = df.drop_duplicates(subset=["date"], keep="last").set_index("date").sort_index()
    # Derive awake_h for calibration features
    df["awake_h"] = df["awake_milli"].astype(float) / 3_600_000.0
    if days_window is not None and days_window > 0:
        df = df.iloc[-days_window:]
    return df


# ---------- math primitives --------------------------------------------------


def sigmoid(x: float | np.ndarray) -> float | np.ndarray:
    """Numerically-stable sigmoid (vector-safe)."""
    x = np.asarray(x, dtype=float)
    out = np.empty_like(x)
    pos = x >= 0
    out[pos] = 1.0 / (1.0 + np.exp(-x[pos]))
    nx = x[~pos]
    out[~pos] = np.exp(nx) / (1.0 + np.exp(nx))
    return out


def _trailing_robust_z(series: pd.Series, window: int = WINDOW,
                       clamp: float = Z_CLAMP, scale_mad: bool = False) -> pd.Series:
    """Robust z = (today - median_trailing) / MAD_trailing, clamped to ±clamp.

    Uses a strictly TRAILING window — today is never part of its own baseline.
    Returns NaN for the first `window` rows (insufficient history).

    If scale_mad=True, MAD is multiplied by 1.4826 to be the consistent
    estimator of σ for Gaussian-distributed data (standard "robust z" in
    statistics — Iglewicz & Hoaglin 1993 use 0.6745/MAD which is the inverse).
    """
    values = series.to_numpy(dtype=float)
    n = len(values)
    out = np.full(n, np.nan)
    for i in range(window, n):
        hist = values[i - window: i]
        hist = hist[~np.isnan(hist)]
        if len(hist) < 3:
            continue
        med = np.median(hist)
        mad = np.median(np.abs(hist - med))
        x = values[i]
        if np.isnan(x):
            continue
        if mad == 0:
            if x == med:
                z = 0.0
            else:
                z = clamp if x > med else -clamp
        else:
            scale = mad * (1.4826 if scale_mad else 1.0)
            z = (x - med) / scale
        out[i] = max(-clamp, min(clamp, z))
    return pd.Series(out, index=series.index, name=f"{series.name}_z")


def compute_z_scores(df: pd.DataFrame, window: int = WINDOW,
                     scale_mad: bool = SCALE_MAD) -> pd.DataFrame:
    """Add hrv_z, rhr_z, skin_temp_z, resp_rate_z columns using trailing robust z.

    Defaults: window=14 (per research-doc §2), scale_mad=True (multiply MAD by
    1.4826 to be the SD-equivalent — improves MAE 11.3 -> 7.8 vs raw MAD).

    The skin_temp_z / resp_rate_z columns are used by the walk-forward
    calibration layer (research-doc §2 illness modifiers). Safe to compute even
    when skin_temp / resp_rate are missing — _trailing_robust_z returns NaN.
    """
    df = df.copy()
    df["hrv_z"] = _trailing_robust_z(df["hrv"], window=window, scale_mad=scale_mad)
    df["rhr_z"] = _trailing_robust_z(df["rhr"], window=window, scale_mad=scale_mad)
    if "skin_temp" in df.columns:
        df["skin_temp_z"] = _trailing_robust_z(df["skin_temp"], window=window, scale_mad=scale_mad)
    if "resp_rate" in df.columns:
        df["resp_rate_z"] = _trailing_robust_z(df["resp_rate"], window=window, scale_mad=scale_mad)
    return df


# ---------- score formula ----------------------------------------------------


def compute_own_recovery(df: pd.DataFrame,
                         hrv_w: float = HRV_W,
                         rhr_w: float = RHR_W,
                         sleep_w: float = SLEEP_W,
                         mapping: str = "sigmoid") -> pd.DataFrame:
    """Add own_recovery (0-100, integer) per the research-doc §2 formula.

    mapping="sigmoid" : research-doc literal, 0.65*sigmoid(hrv_z) + 0.20*sigmoid(-rhr_z) + 0.15*sleep
    mapping="linear"  : 0.65*linmap(hrv_z) + 0.20*linmap(-rhr_z) + 0.15*sleep
                        where linmap(z) = clip(0.5 + 0.5*z/3, 0, 1).
                        Same shape but no sigmoid tail compression.
    """
    df = df.copy()
    hrv_z = df["hrv_z"]
    rhr_z = df["rhr_z"]
    sleep = df["sleep_perf"] / 100.0

    if mapping == "sigmoid":
        hrv_comp = sigmoid(hrv_z)
        rhr_comp = sigmoid(-rhr_z)
    elif mapping == "linear":
        hrv_comp = (0.5 + 0.5 * hrv_z / Z_CLAMP).clip(0.0, 1.0)
        rhr_comp = (0.5 + 0.5 * (-rhr_z) / Z_CLAMP).clip(0.0, 1.0)
    else:
        raise ValueError(f"unknown mapping: {mapping!r}")

    base = hrv_w * hrv_comp + rhr_w * rhr_comp + sleep_w * sleep
    score = (100.0 * base).round().clip(0, 100)
    # Keep NaN where any input is NaN
    nan_mask = hrv_z.isna() | rhr_z.isna() | df["sleep_perf"].isna()
    score[nan_mask] = np.nan
    df["own_recovery"] = score
    return df


# ---------- walk-forward calibration -----------------------------------------
#
# Why: the verbatim formula at MAE 7.76 hits a structural ceiling for the 3
# inputs (HRV, RHR, sleep_perf). The remaining residual correlates with quality
# features WHOOP applies that aren't in the recipe (sleep_efficiency, awake_h,
# skin_temp_z, resp_rate_z). Rather than re-fit the formula globally, we apply a
# rolling residual correction: fit a small OLS on the prior N days' residuals
# and quality features, apply to today. This drops MAE to ~6.85 in walk-forward
# eval and matches WHOOP's drift over time.

CALIB_WINDOW = 120
CALIB_FEATURES = ("sleep_eff", "awake_h", "skin_temp_z", "resp_rate_z")


def compute_own_recovery_calibrated(df: pd.DataFrame,
                                    window: int = CALIB_WINDOW) -> pd.DataFrame:
    """Add own_recovery_calibrated using walk-forward residual correction.

    For each row at index i, fits `whoop_recovery - own_recovery
        ~ sleep_eff + awake_h + skin_temp_z + resp_rate_z + bias`
    on the prior `window` rows, applies to row i.

    Rows with insufficient prior history (first `window` rows) get NaN; the
    backtest filters those out.
    """
    df = df.copy()
    if "own_recovery" not in df.columns:
        raise ValueError("call compute_own_recovery first")
    df["residual"] = df["whoop_recovery"].astype(float) - df["own_recovery"].astype(float)
    feats = list(CALIB_FEATURES)
    # Drop any feature that isn't present (missing in older DBs).
    feats = [f for f in feats if f in df.columns]

    n = len(df)
    out = np.full(n, np.nan)
    for i in range(window, n):
        hist = df.iloc[i - window: i]
        Xtr = hist[feats].fillna(0).to_numpy(dtype=float)
        Xtr = np.column_stack([Xtr, np.ones(len(Xtr))])
        ytr = hist["residual"].to_numpy(dtype=float)
        if np.isnan(ytr).any() or np.isnan(df["own_recovery"].iloc[i]):
            continue
        coefs, *_ = np.linalg.lstsq(Xtr, ytr, rcond=None)
        x_te = df[feats].iloc[i].fillna(0).to_numpy(dtype=float)
        x_te = np.append(x_te, 1.0)
        pred = float(df["own_recovery"].iloc[i] + x_te @ coefs)
        out[i] = max(0.0, min(100.0, pred))
    df["own_recovery_calibrated"] = out
    df = df.drop(columns=["residual"], errors="ignore")
    return df


# ---------- backtest ---------------------------------------------------------


@dataclass
class BacktestResult:
    n: int
    mae: Optional[float]
    rmse: Optional[float]
    pearson_r: Optional[float]
    bias: Optional[float]
    rolling7_r: Optional[list]  # [{date, r}, ...]
    rows: list                  # [{date, hrv, rhr, sleep_perf, own_recovery, whoop_recovery, diff, hrv_z, rhr_z}, ...]
    params: dict

    def summary(self) -> dict:
        return {
            "n": self.n,
            "mae": self.mae,
            "rmse": self.rmse,
            "pearson_r": self.pearson_r,
            "bias": self.bias,
            "params": self.params,
        }


def _rolling_correlation(rows: list[dict], window: int = 7) -> list[dict]:
    if len(rows) < window:
        return []
    out: list[dict] = []
    for i in range(window - 1, len(rows)):
        chunk = rows[i - window + 1: i + 1]
        own_vals = np.array([c["own_recovery"] for c in chunk], dtype=float)
        wh_vals = np.array([c["whoop_recovery"] for c in chunk], dtype=float)
        sx = own_vals.std()
        sy = wh_vals.std()
        if sx > 0 and sy > 0:
            r = float(np.corrcoef(own_vals, wh_vals)[0, 1])
        else:
            r = None
        out.append({"date": chunk[-1]["date"], "r": r})
    return out


def backtest(window: int = WINDOW,
             scale_mad: bool = SCALE_MAD,
             mapping: str = "sigmoid",
             hrv_w: float = HRV_W,
             rhr_w: float = RHR_W,
             sleep_w: float = SLEEP_W,
             variant: str = "calibrated",
             calib_window: int = CALIB_WINDOW,
             df: Optional[pd.DataFrame] = None) -> BacktestResult:
    """Score every day with the chosen formula, return MAE/RMSE/Pearson r vs WHOOP.

    variant in {verbatim, calibrated}. Default is calibrated (walk-forward
    residual correction on quality features — drops MAE 7.76 -> 6.85).
    """
    if df is None:
        df = load_inputs()
    df = compute_z_scores(df, window=window, scale_mad=scale_mad)
    df = compute_own_recovery(df, hrv_w=hrv_w, rhr_w=rhr_w, sleep_w=sleep_w,
                              mapping=mapping)
    if variant == "calibrated":
        df = compute_own_recovery_calibrated(df, window=calib_window)
        score_col = "own_recovery_calibrated"
    elif variant == "verbatim":
        score_col = "own_recovery"
    else:
        raise ValueError(f"unknown variant: {variant!r}")
    valid = df.dropna(subset=[score_col, "whoop_recovery", "hrv_z", "rhr_z"]).copy()
    if len(valid) < 2:
        return BacktestResult(n=len(valid), mae=None, rmse=None, pearson_r=None,
                              bias=None, rolling7_r=[], rows=[], params={})
    own = valid[score_col].astype(float).to_numpy()
    wh = valid["whoop_recovery"].astype(float).to_numpy()
    diff = own - wh
    mae = float(np.mean(np.abs(diff)))
    rmse = float(np.sqrt(np.mean(diff ** 2)))
    bias = float(np.mean(diff))
    r = float(np.corrcoef(own, wh)[0, 1])

    rows = []
    for d, row in valid.iterrows():
        rows.append({
            "date": d.isoformat() if hasattr(d, "isoformat") else str(d),
            "hrv": float(row["hrv"]),
            "rhr": float(row["rhr"]),
            "sleep_perf": float(row["sleep_perf"]),
            "hrv_z": float(row["hrv_z"]),
            "rhr_z": float(row["rhr_z"]),
            "own_recovery": int(row[score_col]),
            "own_recovery_verbatim": int(row["own_recovery"]),
            "whoop_recovery": float(row["whoop_recovery"]),
            "diff": int(row[score_col]) - float(row["whoop_recovery"]),
        })

    return BacktestResult(
        n=len(valid),
        mae=mae,
        rmse=rmse,
        pearson_r=r,
        bias=bias,
        rolling7_r=_rolling_correlation(rows, window=7),
        rows=rows,
        params={
            "window": window,
            "scale_mad": scale_mad,
            "mapping": mapping,
            "hrv_w": hrv_w,
            "rhr_w": rhr_w,
            "sleep_w": sleep_w,
            "variant": variant,
            "calib_window": calib_window if variant == "calibrated" else None,
        },
    )


# ---------- single-day entry point (for the /api/own_scores endpoint) --------


def latest_score(df: Optional[pd.DataFrame] = None,
                 window: int = WINDOW,
                 scale_mad: bool = SCALE_MAD,
                 mapping: str = "sigmoid",
                 hrv_w: float = HRV_W,
                 rhr_w: float = RHR_W,
                 sleep_w: float = SLEEP_W,
                 calib_window: int = CALIB_WINDOW) -> Optional[dict]:
    """Return the latest day's own_recovery (calibrated) + WHOOP side-by-side.

    Returns None if there is no day with a complete score (i.e., not enough
    history for the z-baselines or calibration window yet). Calibrated is the
    primary `own_recovery`; verbatim is exposed as `own_recovery_verbatim`.
    """
    if df is None:
        df = load_inputs()
    df = compute_z_scores(df, window=window, scale_mad=scale_mad)
    df = compute_own_recovery(df, hrv_w=hrv_w, rhr_w=rhr_w, sleep_w=sleep_w,
                              mapping=mapping)
    df = compute_own_recovery_calibrated(df, window=calib_window)
    valid = df.dropna(subset=["own_recovery", "whoop_recovery"])
    if valid.empty:
        return None
    d = valid.index[-1]
    row = valid.iloc[-1]
    calib = row.get("own_recovery_calibrated")
    if pd.isna(calib):
        primary = float(row["own_recovery"])
        kind = "verbatim (insufficient history for calibration)"
    else:
        primary = float(calib)
        kind = "calibrated"
    return {
        "date": d.isoformat() if hasattr(d, "isoformat") else str(d),
        "own_recovery": int(round(primary)),
        "own_recovery_kind": kind,
        "own_recovery_verbatim": int(row["own_recovery"]),
        "whoop_recovery": float(row["whoop_recovery"]),
        "hrv": float(row["hrv"]),
        "rhr": float(row["rhr"]),
        "sleep_perf": float(row["sleep_perf"]),
        "hrv_z": float(row["hrv_z"]),
        "rhr_z": float(row["rhr_z"]),
    }
