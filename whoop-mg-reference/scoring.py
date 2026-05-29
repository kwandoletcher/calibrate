"""Personal-baseline scoring on local openwhoop data.

Every score is the user's own percentile against their own history — no
population norms, no opaque weights. The math is intentionally simple so it's
easy to audit and tweak.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from db import HrSample, get_hr_range
import whoop_db


# ---------- HRV ----------------------------------------------------------------

RR_MIN_MS = 300   # HR 200 bpm — physiological upper limit
RR_MAX_MS = 2000  # HR 30 bpm — physiological lower limit
RR_DIFF_CLAMP_MS = 300  # diffs above this are almost certainly ectopic beats or off-wrist gaps


def rmssd(rr_intervals_ms: list[int]) -> float | None:
    """Root mean square of successive differences (HRV in ms).

    Standard time-domain HRV metric. Same one WHOOP and most consumer wearables
    surface. Needs >=2 consecutive RR intervals to compute.

    Filters: drops RR values outside [RR_MIN_MS, RR_MAX_MS] (gaps, sensor
    glitches), and discards diffs > RR_DIFF_CLAMP_MS (ectopic beats or
    off-wrist transitions). These are standard HRV pre-processing steps.
    """
    clean = [r for r in rr_intervals_ms if RR_MIN_MS <= r <= RR_MAX_MS]
    if len(clean) < 2:
        return None
    diffs = [
        abs(clean[i + 1] - clean[i])
        for i in range(len(clean) - 1)
        if abs(clean[i + 1] - clean[i]) <= RR_DIFF_CLAMP_MS
    ]
    if not diffs:
        return None
    mean_sq = sum(d * d for d in diffs) / len(diffs)
    return math.sqrt(mean_sq)


def aggregate_hrv_for_window(samples: list[HrSample]) -> float | None:
    """Pool all RR intervals from a window of samples and compute one RMSSD."""
    all_rr: list[int] = []
    for s in samples:
        all_rr.extend(s.rr_intervals)
    return rmssd(all_rr)


# ---------- Personal baselines ------------------------------------------------

@dataclass
class Baseline:
    """A rolling distribution of a metric over the past N days."""

    metric: str
    values: list[float]
    median: float
    p10: float
    p90: float

    def percentile_of(self, value: float) -> float:
        """Where does `value` fall in this baseline? Returns 0-100."""
        if not self.values:
            return 50.0
        below = sum(1 for v in self.values if v < value)
        return 100.0 * below / len(self.values)


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return float("nan")
    s = sorted(values)
    k = (len(s) - 1) * (p / 100.0)
    lo = math.floor(k)
    hi = math.ceil(k)
    if lo == hi:
        return s[int(k)]
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def _daily_values(metric_fn, day_count: int, end: date) -> list[float]:
    """Walk N days back from `end`, call metric_fn(day) → float or None, collect."""
    out: list[float] = []
    for offset in range(day_count):
        d = end - timedelta(days=offset)
        v = metric_fn(d)
        if v is not None and not math.isnan(v):
            out.append(v)
    return out


def _hybrid(api_fn, local_fn):
    """Build a metric extractor that prefers WHOOP-API summary, falls back to local raw.

    Used as `_hybrid(whoop_db.daily_hrv, day_hrv)` etc. The two-source pattern
    means historical views see ~2 years of WHOOP-computed data while today's
    live value still comes from openwhoop raw (which is fresher than WHOOP API
    daily aggregates).
    """
    def fn(d: date) -> float | None:
        v = api_fn(d)
        if v is not None:
            return v
        return local_fn(d)
    return fn


def build_baseline(metric: str, daily_values: list[float]) -> Baseline:
    if not daily_values:
        return Baseline(metric=metric, values=[], median=float("nan"), p10=float("nan"), p90=float("nan"))
    return Baseline(
        metric=metric,
        values=daily_values,
        median=_percentile(daily_values, 50),
        p10=_percentile(daily_values, 10),
        p90=_percentile(daily_values, 90),
    )


# ---------- Daily metric extractors -------------------------------------------

def day_resting_hr(d: date) -> float | None:
    """RHR = median of the lowest 5-minute window in the day."""
    start = datetime.combine(d, datetime.min.time())
    end = start + timedelta(days=1)
    samples = get_hr_range(start, end)
    if len(samples) < 60:
        return None
    bpms = [s.bpm for s in samples if s.bpm > 0]
    if len(bpms) < 60:
        return None
    # Sliding 300-second min-window
    window = 300
    best = float("inf")
    for i in range(len(bpms) - window):
        chunk = bpms[i : i + window]
        med = statistics.median(chunk)
        if med < best:
            best = med
    return None if math.isinf(best) else float(best)


def day_hrv(d: date) -> float | None:
    """HRV (RMSSD) computed from all RR intervals captured during the day.

    Real WHOOP computes HRV during deep sleep specifically. We don't have stage
    detection yet, so we use whole-day RR pool as a rough proxy. Refines once
    sleep stages land.
    """
    start = datetime.combine(d, datetime.min.time())
    end = start + timedelta(days=1)
    samples = get_hr_range(start, end)
    return aggregate_hrv_for_window(samples)


def hybrid_hrv(d: date) -> float | None:
    """HRV for day d, WHOOP API summary first, openwhoop raw fallback."""
    v = whoop_db.daily_hrv(d)
    return v if v is not None else day_hrv(d)


def hybrid_resting_hr(d: date) -> float | None:
    """RHR for day d, WHOOP API summary first, openwhoop raw fallback."""
    v = whoop_db.daily_rhr(d)
    return v if v is not None else day_resting_hr(d)


def day_strain(d: date) -> float | None:
    """Crude Edwards TRIMP-style strain estimate.

    TRIMP = sum over HR zones of (minutes in zone × zone weight).
    Zones based on % of max-HR. We use 220-30 as a placeholder max; this can be
    user-configurable later.
    """
    start = datetime.combine(d, datetime.min.time())
    end = start + timedelta(days=1)
    samples = get_hr_range(start, end)
    if not samples:
        return None
    hr_max = 190  # placeholder; ~age 30. TODO: user-configurable.
    weights = [
        (0.50, 1),  # zone 1: 50-60% HRmax, weight 1
        (0.60, 2),
        (0.70, 3),
        (0.80, 4),
        (0.90, 5),  # zone 5: 90-100% HRmax, weight 5
    ]
    minutes_total = 0.0
    for s in samples:
        if s.bpm <= 0:
            continue
        pct = s.bpm / hr_max
        weight = 1
        for threshold, w in weights:
            if pct >= threshold:
                weight = w
        # each sample represents ~1 second
        minutes_total += weight / 60.0
    return minutes_total


def hybrid_strain(d: date) -> float | None:
    """Strain for day d, WHOOP API summary first, openwhoop raw fallback."""
    v = whoop_db.daily_strain(d)
    return v if v is not None else day_strain(d)


# ---------- Composite scores --------------------------------------------------

@dataclass
class TodayScores:
    """0-100 scores derived from your own historical baseline."""

    hrv_today: float | None
    hrv_baseline_median: float | None
    hrv_percentile: float | None
    rhr_today: float | None
    rhr_baseline_median: float | None
    rhr_percentile: float | None
    strain_today: float | None
    strain_baseline_median: float | None
    strain_percentile: float | None
    days_in_baseline: int


def compute_today_scores(today: date | None = None, baseline_days: int = 30) -> TodayScores:
    """Compute today's scores against a rolling N-day baseline (excluding today).

    Baselines use a hybrid extractor: WHOOP-API summary first (years of data),
    falls back to openwhoop raw when the API doesn't have that day. Today's
    live value comes from local raw because WHOOP's daily aggregates lag a day.
    """
    if today is None:
        today = date.today()

    hrv_fn = _hybrid(whoop_db.daily_hrv, day_hrv)
    rhr_fn = _hybrid(whoop_db.daily_rhr, day_resting_hr)
    strain_fn = _hybrid(whoop_db.daily_strain, day_strain)

    baseline_end = today - timedelta(days=1)
    hrv_values = _daily_values(hrv_fn, baseline_days, baseline_end)
    rhr_values = _daily_values(rhr_fn, baseline_days, baseline_end)
    strain_values = _daily_values(strain_fn, baseline_days, baseline_end)

    hrv_today = day_hrv(today)
    rhr_today = day_resting_hr(today)
    strain_today = day_strain(today)

    hrv_baseline = build_baseline("hrv", hrv_values)
    rhr_baseline = build_baseline("rhr", rhr_values)
    strain_baseline = build_baseline("strain", strain_values)

    return TodayScores(
        hrv_today=hrv_today,
        hrv_baseline_median=hrv_baseline.median if hrv_values else None,
        hrv_percentile=(hrv_baseline.percentile_of(hrv_today) if hrv_today is not None and hrv_values else None),
        rhr_today=rhr_today,
        rhr_baseline_median=rhr_baseline.median if rhr_values else None,
        # for RHR lower-is-better, so flip percentile direction
        rhr_percentile=(
            100.0 - rhr_baseline.percentile_of(rhr_today)
            if rhr_today is not None and rhr_values
            else None
        ),
        strain_today=strain_today,
        strain_baseline_median=strain_baseline.median if strain_values else None,
        strain_percentile=(strain_baseline.percentile_of(strain_today) if strain_today is not None and strain_values else None),
        days_in_baseline=max(len(hrv_values), len(rhr_values), len(strain_values)),
    )
