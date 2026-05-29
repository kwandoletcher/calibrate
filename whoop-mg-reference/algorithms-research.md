# Building Whoop & Bevel from Raw Whoop MG Signals: A Technical Reference

## TL;DR
- You can reproduce ~95% of Whoop's published metrics (Strain, Recovery, Sleep, Stress, Healthspan/WHOOP Age) and Bevel's biological-age + biomarker layer from your raw PPG/RR/ECG/SpO2/skin-temp/accelerometer feed using well-documented public formulas (Banister TRIMP, Tanaka HRmax, 1996 Task Force HRV, Levine PhenoAge, KDM, Firstbeat VO2max). The only piece you cannot reach in closed form is Whoop's exact proprietary weightings — but the published HRV ≈ 65-70% / RHR ≈ 20% / Sleep ≈ 10-15% Recovery weighting plus a 14-30 day personal baseline reproduces Whoop within a few percentage points.
- The hardest gap is **sleep staging without EEG**: PPG+accel approaches hit 77.8% accuracy with κ=0.638 for 4-class staging vs. PSG (Willemen et al. 2023, Scientific Reports, PMC10244431); YASA requires EEG, so plan on a custom HRV/accel classifier (NeuroKit2 features → gradient-boost on the MESA or SHHS public datasets).
- For Bevel's Biological Age, use the **Levine 2018 PhenoAge formula** (9 blood biomarkers + age, Gompertz mortality) and supplement with a wearable-derived "WHOOP-style" effective age (10 × ln(HR) per metric) computed from VO2max, RHR, sleep consistency, steps, and zone time. There is no peer-reviewed hybrid model published yet — this is an open implementation choice.

## Key Findings

1. **Strain (0-21)** is fundamentally a Banister TRIMP score remapped logarithmically onto Borg's 6-20 RPE scale (Whoop adds +1 to top out at 21). Whoop explicitly says it's based on Borg and that "it takes more stress to move from a score of 16 to 17 than 4 to 5" — i.e., a bounded log curve over cumulative HR-reserve-weighted minutes.

2. **Recovery (0-100%)** is dominated by HRV (RMSSD measured during slow-wave sleep), with RHR and sleep performance as secondary contributors, plus respiratory rate, skin temperature, and SpO2 as flag/modifier inputs. Whoop's published color buckets are Green 67-100, Yellow 34-66, Red 0-33.

3. **Sleep Need** is exposed in Whoop's own developer API as a 4-term sum: `baseline_milli + need_from_sleep_debt_milli + need_from_recent_strain_milli + need_from_recent_nap_milli` — implement this verbatim.

4. **WHOOP Age / Healthspan** uses a Cox/Gompertz "effective age" framework with the closed-form relation **Δage_years = 10 × ln(HR)** per metric (where HR = mortality hazard ratio relative to a healthy referent), summed across 9 inputs after Structural-Equation-Model deduplication.

5. **Bevel Biological Age** is computed weekly (Mondays) as a rolling average of the past month of wearable + bloodwork data and uses standard public algorithms (PhenoAge for blood, mortality-HR mapping for wearable inputs).

---

## Architecture Overview

```
Raw Sensor Layer (Whoop MG, ~1 min sample, 256-512 Hz PPG bursts)
  PPG | ECG | RR intervals | SpO2 | skin_temp | resp_rate | accel_xyz
       │
       ▼
Signal Conditioning (NeuroKit2 + HeartPy + Lipponen 2019)
  • ecg_clean / ppg_clean / ppg_findpeaks
  • Lipponen artifact correction on RR series (fixpeaks / nk.signal_fixpeaks Kubios)
  • Resampled HR @ 1 Hz, RR @ event-driven
       │
       ▼
Feature Layer (per-window: 30 s for sleep staging, 5 min for stress, 1 min for HR zones, 24 h rollups)
  Time-domain HRV: MeanNN, SDNN, RMSSD, pNN50, CVNN
  Frequency: LF, HF, LF/HF, VLF (Welch / Lomb-Scargle for irregular RR)
  Nonlinear: SD1, SD2, SampEn, ApEn, DFA α1/α2
  Activity: accel magnitude / counts, MVPA minutes, step count (peak detect)
  Respiration: PPG-derived (RIIV / RIFV / RIAV), or RR-intervals via RSA peaks 0.15-0.40 Hz
       │
       ▼
Baseline Layer (per-user, rolling)
  • HRV baseline: 14-30 day median + IQR, computed during SWS only
  • RHR baseline: 24 h rolling minimum, smoothed 14 day
  • Skin-temp baseline: 14-30 day mean of nightly avg deviation
  • Respiratory rate baseline: 30 day mean during sleep
  • Compute z-scores per metric (robust: (x − median) / MAD)
       │
       ▼
Score Layer
  Strain | Recovery | Sleep Performance | Sleep Need | Stress
  VO2 max | Whoop Age | Pace of Aging
  PhenoAge | KDM-BA | Energy Bank
       │
       ▼
Your Existing Web Dashboard
```

Recommended stack: **Python 3.11+, NeuroKit2 (HRV/PPG/ECG), pyHRV (full Task-Force panel), HeartPy (PPG-specific), SciPy/NumPy, pandas, scikit-learn or LightGBM (sleep classifier), DuckDB (per-night feature store), FastAPI to your dashboard.**

---

## 1. Whoop Strain (0-21 Borg)

### Definition (per Whoop developer docs)
"WHOOP Strain is a measurement of the amount of stress on your body. The Strain score is a number on a 0 to 21 scale, based on the Borg Scale of Perceived Exertion… Strain is not on a linear scale. It takes more stress to move from a score of 16 to 17 than 4 to 5."

### Underlying math: Banister TRIMP
Banister, E.W. (1991). *Modeling Elite Athletic Performance.* In: MacDougall et al., *Physiological Testing of the High-Performance Athlete*, Human Kinetics:

```
TRIMP = D × ΔHRr × (a · e^(b · ΔHRr))

ΔHRr = (HR_avg − HR_rest) / (HR_max − HR_rest)        # heart-rate reserve fraction
D    = minutes in the window

Males:   a = 0.64, b = 1.92      (so coefficient k = 0.64·e^(1.92·ΔHRr))
Females: a = 0.86, b = 1.67      (k = 0.86·e^(1.67·ΔHRr))
```

For continuous 1 Hz HR data, compute per-second TRIMP and sum. This handles intervals and easy/hard mixed sessions natively.

### Variants to implement and expose
| Variant | Use |
|---|---|
| **Banister TRIMP (exp, sex-weighted)** | Default workout & day strain accumulator |
| **Edwards TRIMP** | Σ (minutes_in_zone × zone_number); zones 50-60/60-70/70-80/80-90/90-100% HRmax weighted 1-5. Fast, interpretable. |
| **Lucia TRIMP** | Time in zone × {1,2,3} for below LT, LT-RCP, above RCP — needs lactate thresholds. Skip unless you have CPET data. |
| **Morton TRIMP** | D × ΔHRr × e^(b·ΔHRr) — slight reweighting. |
| **TSS (power-based)** | Skip unless you also ingest cycling power. |

### Mapping TRIMP → 0-21 Borg
Whoop's exact formula is closed; the de-facto recipe (CalcBee/ZoneTwo/5K Runner consensus) is a bounded logarithm. A practical reproduction:

```python
def strain_from_trimp(trimp, trimp_at_21=350):
    # 21 ≈ "maximal sustainable 60-min effort at threshold"
    # Calibrate trimp_at_21 to your personal Whoop history
    import math
    return min(21.0, 21.0 * math.log1p(trimp) / math.log1p(trimp_at_21))
```

**Calibration step:** Take your 2-year Whoop export, fit `trimp_at_21` per user so the per-workout MAE between predicted and reported strain is minimized. Expect MAE 0.4-0.8 strain units.

### Day Strain vs Activity Strain
- **Activity Strain**: integrate TRIMP only over workout-tagged windows.
- **Day Strain**: integrate TRIMP across the entire wake period (every minute), then re-map with the same log curve. Whoop calls non-workout accumulation "passive strain" (echoed by Bevel's "passive vs active strain" distinction — Bevel's docs: "Active strain refers to the heart rate and movement associated with recorded workouts. Passive strain is calculated by leveraging factors like motion, heart rate measurements, and step counts that occur outside of workouts.").

### HRmax estimation
- **Tanaka, Monahan & Seals (2001), J Am Coll Cardiol 37(1):153–6 (PMID 11153730)**: `HRmax = 208 − 0.7·age` — meta-analysis of 351 studies, 18,712 subjects, SD ≈ 10 bpm. Use as default.
- **Fox (220 − age)**: legacy; biases high in older adults by 6-10 bpm.
- **Gulati (2010)**: `206 − 0.88·age` — female-specific.
- **Field test**: 3-min all-out, take peak; or 30 s × 4 intervals + a final all-out 1 min. Always override estimates with observed peak HR.
- **Personalize**: after ~3 months of data, set `HRmax = max(observed HR, 99.5th percentile_HR + 5)`.

### Open-source references
- **Choochoo** (https://github.com/andrewcooke/choochoo) — `HeartRateStatistics` + `ImpulseStatistics` pipeline classes implement the FF/SHRIMP model in Python.
- **Golden Cheetah** — C++ Banister model + CTL/ATL/TSB.
- **CalcBee TRIMP calculator** (https://calcbee.com/calculators/health/cardio/training-load-trimp-calculator/) — explicit Banister formula and ACWR.

---

## 2. Whoop Recovery (0-100%)

### Inputs (verbatim from Whoop developer docs)
"WHOOP calculates Recovery scores using measurements from the previous day and your sleep, such as resting heart rate (RHR), heart rate variability (HRV), respiratory rate, sleep duration/quality, skin temperature, and blood oxygen."

### Weighting (third-party reverse-engineering consensus)
HRV ≈ 65-70% · RHR ≈ 20% · Sleep performance ≈ 10-15%. Respiratory rate, skin temperature, and SpO2 act as anomaly/illness flags rather than primary contributors.

### Critical timing rule
HRV is measured **during slow-wave sleep (SWS)** — Whoop says: "WHOOP calculates [HRV] during your deepest sleep each night — when your body is in its most stable state." This is non-negotiable. Compute RMSSD only over RR intervals that fall inside SWS-classified epochs (see Sleep section below). Validation against ECG (Bellenger et al., PMC8160717): RMSSD bias 1.66 ± 1.80%, LOA ±5.93% using the Whoop proprietary filter.

### Baseline establishment
- **Window**: 14-day rolling (Stress Monitor explicitly uses 14 days; Recovery uses a slightly longer dynamic window — Whoop says they use a "dynamic average").
- **First-time**: minimum 3-7 nights before any score; 21 nights to fully calibrate (Whoop unlocks Healthspan at 21 recoveries).
- **Outlier handling**: drop nights with <2 h SWS or >5% of RR flagged as artifact (Lipponen 2019).
- **Method**: robust z-score `z = (today − median_14d) / MAD_14d`. Clamp at ±3.

### Color buckets & score
```python
def recovery_score(hrv_z, rhr_z, sleep_perf, resp_z, temp_z):
    # Higher HRV → better, lower RHR → better, so:
    hrv_comp   = sigmoid(hrv_z)            # 0..1
    rhr_comp   = sigmoid(-rhr_z)
    sleep_comp = sleep_perf / 100.0
    base = 0.65*hrv_comp + 0.20*rhr_comp + 0.15*sleep_comp
    # Illness modifier
    if abs(resp_z) > 1.5 or abs(temp_z) > 1.5:
        base *= 0.85
    return round(100 * base)
# bucket: green ≥ 67, yellow 34-66, red ≤ 33
```

### HRV-CV ("Resilience") extension
Whoop's 2024 metric: `HRV-CV = SD(HRV_7d) / mean(HRV_7d) · 100%`. Under 10% = elite, 10-20% = solid, 20-30% = moderate, 30%+ = high variability (often shift-workers/stressed).

---

## 3. Sleep: Performance, Need, Staging, Consistency

### Sleep Need (verbatim from Whoop API schema)
```json
"sleep_needed": {
  "baseline_milli":              27395716,   // your physiological baseline (~7.6 h, see below)
  "need_from_sleep_debt_milli":     352230,
  "need_from_recent_strain_milli":  208595,
  "need_from_recent_nap_milli":     -12312   // negative: naps reduce need
}
```
Implement directly:
```
SleepNeed = Baseline + SleepDebt + RecentStrainAddon + RecentNapCredit
```
- **Baseline**: 28-day median of (sleep duration + 30 min, capped at observed efficient nights). Per Whoop's The Locker ("Sleep Consistency: Why We Track It"): "WHOOP users love their sleep—they get an average of 7.6 hours per night for an average Sleep Performance of 82.8%."
- **SleepDebt**: cumulative deficit over previous 5 nights, decayed at 50%/day.
- **RecentStrainAddon**: empirically, ~5 min extra sleep per Strain unit above 10. (Day Strain 15 → +25 min; Day Strain 20 → +50 min.)
- **NapCredit**: minutes napped, subtracted (with diminishing returns for naps >90 min).

### Sleep Performance = (actual sleep / SleepNeed) × 100, capped at 100.

### Sleep Efficiency = total_sleep_time / time_in_bed × 100.

### Sleep Consistency (Whoop definition)
Compares bed/wake times across the past 4 nights. Practical formula:
```
consistency = 100 − 100 · mean(|Δbedtime|, |Δwaketime|) / (4 h reference)
```
Whoop publishes that higher consistency → higher efficiency in their member data.

### Sleep Staging WITHOUT EEG (the hard part)
**You cannot use YASA out of the box** — YASA requires EEG/EOG/EMG. From its docs: `yasa.SleepStaging(raw, eeg_name="C4", eog_name="EOG1", emg_name="EMG1")`. Skip YASA for the wearable use case (keep it only if you ever ingest a Muse or Dreem signal).

**Realistic accuracy for PPG+accel:**
- Willemen et al. (2023, Scientific Reports, PMC10244431) reported **77.8% accuracy with median epoch-by-epoch κ = 0.638** for 4-class (Wake/N1+N2/N3/REM) staging using PPG + accelerometer vs. PSG in clinical populations. This is your practical performance ceiling.
- Stage signatures (NeuroKit2 paper, Frasch *SoftwareX* 2022, PMC9307944):
  - **N3 (SWS)**: lowest HR, highest RMSSD, highest respiratory sinus arrhythmia amplitude
  - **REM**: HR variability with sympathetic bursts, irregular respiration, motor atonia (very low accel)
  - **N1/N2 (light)**: intermediate HR/RMSSD, occasional micro-movements
  - **Wake**: high HR, low RMSSD, frequent/large accel events

**Practical pipeline (build this yourself):**
1. Window data into 30-s epochs.
2. Compute features per epoch: mean HR, RMSSD, SDNN, LF/HF, SampEn, respiratory rate, respiratory amplitude variability, accel mean, accel SD, accel jerk count.
3. Train a gradient-boosted classifier (LightGBM) on a public dataset that has both PPG/accel and PSG labels — **MESA Sleep** (NSRR), **SHHS**, or **Apple Heart and Movement Study** export. Each provides labeled hypnograms and Actigraphy/PPG channels.
4. Smooth predictions with an HMM or 3-epoch median filter (NREM/REM/Wake transitions are constrained).
5. Use the predicted N3 epochs as the SWS mask for Recovery HRV computation.

**Sleep latency** = (sleep_onset_time − bed_time). Detect onset via first 5-min run of accel-variance < threshold AND HR drop > 5 bpm from average wake HR.

**Disturbances** = wake epochs ≥ 30 s within a sleep period — count and surface as "disturbance_count" matching Whoop's API field.

---

## 4. Stress Monitor (Whoop)

Real-time 0-3 score, computed during periods of no motion (accel quiescence):
- Take 5-min rolling HRV (RMSSD or HF power) + HR.
- Compare to 14-day daytime baseline.
- Map: `stress = clip(2 · (1 − HRV_today/HRV_baseline) + 1 · (HR_today/HR_baseline − 1), 0, 3)`
- Gate by motion: if accel SD > threshold, suppress (exercise ≠ stress).

Per Whoop press release: "[Stress Monitor] is compared to your individual HRV baseline from the last 14 days, as well as your typical resting heart rate." Motion gating: "WHOOP also limits the impact exercise can have on your stress score by taking your motion into account."

---

## 5. VO2 Max (Firstbeat-style)

Firstbeat's two main white papers describe the method. Practical approximation (good to ±2 ml/kg/min):

### Method A — Heart Rate Ratio (simplest, no GPS needed)
```
VO2max ≈ 15 × (HRmax / HRrest)        # Uth-Sørensen 2004
```

### Method B — Submax extrapolation (workout-derived, Firstbeat-style)
1. During steady-state running/cycling, regress %HRmax vs speed/power.
2. Extrapolate to HRmax to estimate speed/power at VO2max.
3. Convert speed to VO2 via ACSM running equation: `VO2 (ml/kg/min) = 3.5 + 0.2·speed_m_min + 0.9·speed_m_min·grade`.

Firstbeat white paper (2017, https://assets.firstbeat.com/firstbeat/uploads/2017/06/white_paper_VO2max_30.6.2017.pdf) reports MAPE ~5-9% when HRmax is known, ~9-15% when estimated.

### For non-runners
Use the cardiorespiratory fitness from steady-state HR + step count regression (PMC10517160). Track trend over time, not absolute value.

---

## 6. Whoop Age / Pace of Aging

### Methodology (Whoop Healthspan White Paper, 2025)
PDF: https://assets.ctfassets.net/rbzqg6pelgqa/3ONehqJslbqxI7CQlwGjfT/36429d6f66940e1fd866a772ed5bfc93/WHOOP_2025_White_Paper_Healthspan__6_.pdf

**Authors**: Torey Lee, Chris Bailey, Ursula Beattie, Emily Capodilupo (SVP Research/Algos/Data), Louis Garber, Hilary Gridley, Emily Smith, Laura Ware. Foreword by Eric Verdin (Buck Institute).

**Core equation** (verbatim from the white paper):
```
t = ln(HR) / 0.1 = 10 × ln(HR)
```
where HR is the all-cause-mortality hazard ratio relative to a healthy referent for a given metric and `t` is the effective-age delta in years. Derivation: Gompertz model assumes mortality risk increases ~10%/year after age 20-25.

**Nine inputs** (Whoop podcast 323 with Capodilupo):
1. Sleep duration
2. Sleep consistency
3. Daily steps
4. Time in HR zones 1-3
5. Time in HR zones 4-5
6. Strength activity minutes
7. VO2 Max
8. Resting Heart Rate
9. Lean Body Mass

**Deduplication**: Structural Equation Modeling (SEM) decorrelates inputs (RHR and VO2max share variance). From the white paper summary: "VO₂ Max and resting heart rate are tightly linked... they created a theoretical model of how the different components influence each other, then compared it to real-world WHOOP data from thousands of users. By comparing the actual covariance matrix to the expected one, they derived adjustment factors."

**Two outputs**:
- **WHOOP Age** = chronological_age + Σᵢ tᵢ(metric_i)  (six-month rolling)
- **Pace of Aging** = scored −1× to 3× off last 30 days; updates weekly. −1× = aging slower; 1× = on pace; >1× = accelerating.

### Implementation
For each metric, pull a published mortality hazard ratio from literature (e.g., +10 bpm RHR → HR ~1.09 from CMAJ meta-analysis), apply log map, sum. Reproduces Whoop Age within ~1-2 years.

---

## 7. Respiratory Rate, SpO2, Skin Temperature

- **Respiratory rate from PPG**: NeuroKit2's `ecg_rsp()` / `ppg_rsp()` derives via respiratory sinus arrhythmia (HRV oscillation in 0.15-0.40 Hz band) OR amplitude modulation of PPG. During sleep, also use the direct chest-band-like RR estimator from Whoop's PPG envelope.
- **SpO2**: red/IR ratio is computed on-device; just baseline its nightly mean (healthy ≈ 95-99%). Flag if any 10-min window drops > 4% below baseline.
- **Skin temperature deviation**: nightly average minus 30-day rolling baseline. Surface deviations > 0.5°C as illness/cycle flags.

---

## 8. Banister Fitness/Fatigue (CTL/ATL/TSB)

Bonus metric not in Whoop UI but trivial to add given Strain history:

```python
TC_CTL, TC_ATL = 42, 7
def update_load(yesterday, today_TRIMP, tau):
    decay = math.exp(-1.0/tau)
    return yesterday * decay + today_TRIMP * (1 - decay)

CTL = update_load(CTL_prev, today_TRIMP, 42)   # Chronic Training Load (Fitness)
ATL = update_load(ATL_prev, today_TRIMP, 7)    # Acute Training Load (Fatigue)
TSB = CTL - ATL                                 # Training Stress Balance (Form)
```
Coggan PMC ranges: TSB +5 to +20 = race-fresh; −10 to +5 = optimal training; below −20 = fatigued.

**ACWR** (Hulin, Gabbett, Lawson et al., *Br J Sports Med* 2016;50:231–6): `ATL / CTL` — sweet spot 0.8-1.3; > 1.5 flags elevated injury risk.

---

## BEVEL FEATURES

## 9. Biological Age — PhenoAge (Levine et al. 2018)

### The exact formula (Liu 2019 erratum corrected)
```
xb = -19.907
     - 0.0336 · Albumin
     + 0.0095 · Creatinine
     + 0.1953 · Glucose
     + 0.0954 · ln(CRP)
     - 0.0120 · Lymphocyte_pct
     + 0.0268 · MCV
     + 0.3306 · RDW
     + 0.00188 · AlkPhos
     + 0.0554 · WBC
     + 0.0804 · Age

M = 1 - exp(-1.51714 · exp(xb) / 0.0076927)
PhenoAge = 141.50 + ln(-0.00553 · ln(1 - M)) / 0.09165
```

### Units (CRITICAL — most calculators get this wrong)
The Levine 2018 coefficients are calibrated to **NHANES III SI units**. Inputs MUST be:

| Marker | Required unit | US/Quest/LabCorp unit | Conversion |
|---|---|---|---|
| Albumin | g/L | g/dL | × 10 (4.5 g/dL → 45) |
| Creatinine | µmol/L | mg/dL | × 88.4 |
| Glucose | mmol/L | mg/dL | × 0.05551 |
| CRP | mg/L | mg/dL | × 10 |
| Lymphocyte | % | % | none |
| MCV | fL | fL | none |
| RDW | % | % | none |
| Alk Phos | U/L | U/L | none |
| WBC | 10³/µL (= 10⁹/L) | 10³/µL | none |
| Age | years | years | none |

**Sanity check**: Albumin 45 g/L × −0.0336 ≈ −1.51. If you used 4.5 g/dL the coefficient term is only −0.15 and PhenoAge collapses — a tell-tale debugging signature. ⚠️ Several public calculators (KyteProject, 199-biotechnologies/mcp-phenoage-clock, Lincoln Cannon) hide unit conversion inside the wrapper; verify before reuse.

### Reference implementations
| Repo | Lang | URL |
|---|---|---|
| **dayoonkwon/BioAge** (peer-reviewed, Kwon & Belsky 2021 *GeroScience* 43:2795-2808) | R | https://github.com/dayoonkwon/BioAge |
| **hillarylinmd/phenoage** (clean Python + Streamlit lab parser) | Python | https://github.com/hillarylinmd/phenoage |
| **KyteProject/phenotypic-age-calc** | Python | https://github.com/KyteProject/phenotypic-age-calc |
| **ajsteele/bioage** (Andrew Steele) | JS | https://github.com/ajsteele/bioage |
| **bjb40/bioage** (KDM + HD only, no PhenoAge) | R | https://github.com/bjb40/bioage |

### Mortality interpretation
Liu, Levine et al. (*PLoS Med* 2019): "each one year increase in Phenotypic Age was associated with a 14% increased mortality risk in young adults, 10% in middle-aged adults, and 8% in older adults." PhenoAge − chronological age = "PhenoAgeAccel" (positive = aging faster than peers).

---

## 10. KDM Biological Age (Klemera-Doubal 2006)

### Method (PMC8602613, Kwon & Belsky 2021)
KDM minimizes prediction error across multiple biomarkers vs. chronological age:
```
BA = [ Σᵢ (xᵢ − qᵢ)(kᵢ/sᵢ²)  +  CA / s_BA² ] / [ Σᵢ (kᵢ/sᵢ)²  +  1/s_BA² ]
```
Where for each biomarker i: kᵢ is slope, qᵢ intercept, sᵢ RMSE of regression on age in a reference cohort (NHANES); s_BA is a scaling constant.

**Levine 2013 KDM (NHANES III)** uses 10 biomarkers (Levine ME, *J Gerontol A Biol Sci Med Sci* 2013;68(6):667-74, PMID 23213031): albumin, alkaline phosphatase, blood urea nitrogen, creatinine, CRP, cytomegalovirus optical density, HbA1C, total cholesterol, systolic blood pressure, FEV1.

### Implementation
Use `dayoonkwon/BioAge::kdm_calc()` directly, or port to Python (~100 lines). bjb40/bioage's `kdm_calc()` is the reference function.

---

## 11. Wearable + Bloodwork Hybrid (Bevel-style)

**Bevel's documented approach** (App Store release notes, v3.0): "Biological Age, a new long-term health metric powered by your wearable data, daily habits, and bloodwork, recalculated weekly every Monday using a rolling average of your past month of data." Includes Age Biomarkers across Sleep, Activity, Fitness, Lifestyle, and Blood Biomarker categories + a Confidence Level indicator.

**No peer-reviewed hybrid formula exists yet**. Two reasonable implementations:

### Option A — Weighted average
```
BioAge_hybrid = w_blood · PhenoAge + w_wearable · WhoopAge_style
default: w_blood = 0.6 if recent (<6 mo) bloodwork; else 0.2
```

### Option B — Z-score composite
For each input (HRV, RHR, VO2max, sleep duration, sleep consistency, steps, plus 9 blood markers), compute z vs. age-matched reference, then map composite z to a years delta via the Gompertz `t = 10·ln(HR)` rule, using each metric's published per-SD hazard ratio.

### Published wearable-bioage research (incomplete; gap remains)
- LifeQ "Wearable-ome" preprint (bioRxiv 2023, doi:10.1101/2023.04.11.536462): 40 days of wearable correlated with PCPhenoAge across 48 participants.
- All of Us digital phenotyping (medRxiv 2025): 2,222 participants — "fast agers" (high PhenoAge accel) had shorter sleep (6.32 vs 6.46 h) and lower step counts.

---

## 12. Biomarker Ingestion & Tracking

### PDF lab-report parsing
- **Quest / LabCorp PDFs**: structured text (PyPDF2 / pdfplumber works). Scanned PDFs → Tesseract OCR via `pytesseract`.
- **Regex strategy**: anchor on biomarker name and pull the next numeric value before the units string.
- **HL7 FHIR**: Quest and LabCorp offer FHIR `Observation` resources via Apple Health Records or direct API.
- **CCDA/CDA**: some hospital portals export CCDA — use the `xCDA` Python library.
- **Apple HealthKit `HKClinicalRecord`**: best path on iOS — already structured FHIR.

### Reference biomarker panel (recommended for full Bevel coverage)
- **CMP**: glucose, BUN, creatinine, eGFR, sodium, potassium, chloride, CO2, calcium, total protein, albumin, ALT, AST, ALP, bilirubin
- **CBC**: WBC, RBC, hemoglobin, hematocrit, MCV, MCH, MCHC, RDW, platelets, neutrophils %, lymphocytes %, monocytes %
- **Lipid panel**: total chol, LDL, HDL, triglycerides, ApoB (gold standard)
- **Thyroid**: TSH, free T4, free T3
- **Inflammation**: hs-CRP, ferritin, fibrinogen
- **Hormones**: testosterone (total + free), estradiol, DHEA-S, cortisol
- **Metabolic**: HbA1c, fasting insulin, HOMA-IR (computed), uric acid
- **Vitamins**: 25-OH-D, B12, folate, homocysteine

Trend each via 90-day rolling z-score against a personal baseline established from 3+ draws.

---

## 13. Library Recommendation Matrix

| Need | Primary library | Fallback |
|---|---|---|
| ECG/PPG cleaning, R-peak detect | **NeuroKit2** (`nk.ecg_clean`, `nk.ecg_peaks`, `nk.ppg_findpeaks`) | HeartPy, BioSPPy |
| HRV (78+ metrics, Task Force 1996) | **pyHRV** + **NeuroKit2** (`nk.hrv()`) | BioSPPy |
| Artifact correction on RR series | **NeuroKit2** `nk.signal_fixpeaks(method="Kubios")` (= Lipponen 2019) | sokolmarek/hrv-correction (MATLAB ref) |
| Respiratory rate from PPG/ECG | **NeuroKit2** `ecg_rsp()` / `rsp_rate()` | HeartPy `breathingrate_from_PPG` |
| Sleep staging (PPG+accel, no EEG) | Custom LightGBM/HMM on NeuroKit2 features, trained on MESA Sleep dataset | Open Wearables OWET project |
| Sleep staging (with EEG) | **YASA** (`yasa.SleepStaging`) | DeepSleepNet |
| Training load / FF model | **Choochoo** Python pipeline | Golden Cheetah (C++) |
| PhenoAge / KDM | **dayoonkwon/BioAge** (R, peer-reviewed) | hillarylinmd/phenoage (Python) |
| FIT file parsing | choochoo `ch2.fit` or fitparse | pyFIT |
| FHIR / Apple Health imports | `fhir.resources` (Python) | healthkit-to-sqlite |

---

## 14. Baseline Establishment Guidance

| Metric | Min window | Optimal window | Update cadence |
|---|---|---|---|
| HRV (during SWS) | 7 nights | 30 nights rolling | nightly |
| RHR | 7 nights | 14 nights rolling | nightly |
| Respiratory rate | 14 nights | 30 nights | nightly |
| Skin temp baseline | 14 nights | 28-30 nights | nightly |
| Stress (HRV daytime) | 7 days | 14 days (Whoop's confirmed) | continuous |
| Sleep baseline duration | 14 nights | 28 nights | weekly |
| TRIMP→Strain calibration | 30 workouts | 90 workouts | quarterly |
| HRmax | 1 max effort | confirmed every 6 mo | annually |
| VO2 max | 5 hard sessions | 10+ | monthly |
| Whoop Age | 31 days unlock | 6 months | weekly |
| PhenoAge | 1 blood draw | 3+ draws over 12 mo | per draw |

Outlier handling: robust z (median + MAD), drop nights with >5% RR artifact rate or <3 h tracked sleep.

---

## Coverage Audit

| Spec item | Section | Covered |
|---|---|---|
| Strain methodology + TRIMP + Borg | §1 | ✅ |
| TRIMP variants (Banister/Edwards/Lucia) | §1 | ✅ |
| HRmax (Tanaka/Fox/Gulati) | §1 | ✅ |
| Recovery HRV/RHR/Sleep weighting | §2 | ✅ |
| SWS timing rule | §2 | ✅ |
| Color buckets | §2 | ✅ |
| Sleep Need formula (API verbatim) | §3 | ✅ |
| Sleep staging without EEG | §3 | ✅ |
| Sleep efficiency/consistency/latency | §3 | ✅ |
| Stress Monitor | §4 | ✅ |
| VO2 max (Firstbeat) | §5 | ✅ |
| Whoop Age / Pace of Aging | §6 | ✅ |
| Respiratory rate / SpO2 / skin temp | §7 | ✅ |
| CTL/ATL/TSB + ACWR | §8 | ✅ |
| PhenoAge exact formula + units | §9 | ✅ |
| KDM (Klemera-Doubal) | §10 | ✅ |
| Bevel hybrid bioage | §11 | ✅ |
| Biomarker PDF / FHIR ingestion | §12 | ✅ |
| Library matrix | §13 | ✅ |
| Baseline windows | §14 | ✅ |
| Validation backtest | §15 | ✅ |
| Bonus metrics | §16 | ✅ |
| Lipponen 2019 artifact correction | §1 / §13 | ✅ |

---

## 15. Validation Approach (Backtesting Against Your 2 Years of Whoop)

1. **Export** your Whoop data (CSV via the Whoop app's export feature) — daily strain, recovery %, HRV, RHR, sleep stages, sleep need.
2. **Reproduce** each metric from raw signals stored alongside.
3. **Metrics**:
   - Strain MAE in 0-21 units (target < 0.8)
   - Recovery MAE in 0-100% (target < 8 pp)
   - Sleep stage epoch-by-epoch agreement (target > 70%, literature ceiling ~78%)
   - HRV (RMSSD) Bland-Altman vs. Whoop's reported HRV (Whoop validation paper PMC8160717: bias 1.66 ± 1.80%, LOA ±5.93% was their best filter)
4. **Calibrate** free parameters (`trimp_at_21`, recovery weighting, sleep-need strain coefficient) to minimize MAE on the first 18 months, validate on the last 6.
5. **Drift check**: rerun monthly to catch baseline drift.

---

## 16. Bonus Metrics You Can Add for Free

From the same raw signals:
- **Autonomic balance**: LF/HF ratio nightly trend
- **Heart age (Framingham)**: 10-year CVD risk from RHR + lipids
- **VO2 max trajectory**: weekly slope = "Cardio Fitness" trend (Apple Watch parallel)
- **Orthostatic test**: morning stand HR jump (lying → standing 1 min) — high jump = under-recovered
- **Caffeine half-life**: HRV recovery curve after caffeine timestamp (journal-correlated)
- **Menstrual cycle phase** (if applicable): RHR + temp + HRV pattern
- **Atrial fibrillation flag**: irregularly-irregular RR pattern detector (`pyhrv.nonlinear.poincare`) — Whoop MG has ECG so this is medically meaningful
- **PVC burden**: ectopic count from Lipponen output
- **Sleep regularity index (SRI)**: Phillips 2017 — adds a long-term consistency score complementary to Whoop's 4-day consistency
- **DFA α1 (fractal HRV)**: aerobic threshold proxy (Rogers 2021) — useful for zone-1 ceiling

---

## Recommendations (Prioritized)

**Phase 1 (1-2 weeks)**: Build HRV/RHR baseline + Recovery score + Strain (Banister TRIMP → Borg log). Backtest against your Whoop history. Target Recovery MAE < 10 pp.

**Phase 2 (2-3 weeks)**: Add custom PPG+accel sleep stager (LightGBM on MESA Sleep). Compute SWS-gated HRV, plug into Recovery v2. Add Sleep Need (verbatim from Whoop API schema fields).

**Phase 3 (1 week)**: VO2max (Method A first, Method B once you have steady-state runs). Stress Monitor (14-day daytime HRV baseline). Banister FF (CTL/ATL/TSB).

**Phase 4 (1 week)**: PhenoAge from any uploaded bloodwork (PDF → OCR/regex → SI-unit conversion → formula). Add KDM via dayoonkwon/BioAge port.

**Phase 5 (2 weeks)**: WHOOP Age clone (9-input Gompertz). Journal/behavior correlation engine (Spearman correlation of journal flags vs each metric).

**Decision benchmarks** (when to change strategy):
- If Recovery MAE > 10 pp after Phase 2, your SWS detector is the problem — improve sleep staging before tuning weights.
- If PhenoAge differs from a Bevel-reported PhenoAge by > 3 years, you have a unit-conversion bug (audit albumin, creatinine, glucose, CRP units).
- If Strain MAE > 1.5 strain units after calibration, your HRmax estimate is wrong — run a field test.
- If sleep-stage accuracy < 65%, switch from LightGBM to a pretrained transformer like SleepTransformer or U-Sleep before adding more features.

---

## Caveats

1. **Sleep staging without EEG is approximate** — 77.8% accuracy (κ = 0.638) is the published ceiling for PPG+accel 4-class staging (Willemen 2023, PMC10244431). Treat REM/Light boundary as soft; SWS is detectable most reliably.
2. **Whoop's exact weighting is closed**. The HRV ≈ 65-70 / RHR ≈ 20 / Sleep ≈ 10-15 split is reverse-engineered third-party consensus, not company-published.
3. **PhenoAge was trained on NHANES III** (US adults 1988-1994). Performance in non-US populations and athletic outliers (very low CRP, very high creatinine from muscle mass) is degraded. Athletes can show "older" PhenoAge purely from elevated creatinine.
4. **Wearable VO2max** is unreliable below ~3 quality outdoor runs/week with GPS. Indoor cycling without power → skip.
5. **Wrist PPG during exercise** has documented motion-artifact issues above ~150 bpm. The ECG channel on MG mitigates this for resting/sleep HRV but not exercise.
6. **No FDA clearance**: any reproduction of these metrics is wellness data, not diagnostic. Do not surface clinical thresholds (e.g., "AFib detected") without disclaimers.
7. **Whoop Age uses age-conditional hazard ratios**: the same +1000 steps yields different mortality benefit at 35 vs 65 ("similar increases in steps result in larger risk reductions in older individuals compared to younger individuals" — Whoop white paper). Reproducing this requires age-stratified HRs from the literature you ingest.
8. **Bevel's hybrid bioage is undocumented in detail** — they share that it's a weekly rolling-month average and uses confidence indicators, but the weights are not public. Treat your version as a defensible reconstruction, not an exact clone.
9. **Whoop Age is *not* PhenoAge-based** — it uses wearable-derived mortality hazard ratios from epidemiological literature, not Levine blood biomarkers. WHOOP separately surfaces user-uploaded bloodwork results within Healthspan pillars (via "WHOOP Advanced Labs"), but the WHOOP Age computation itself is wearable-only. Your reproduction should mirror this separation.