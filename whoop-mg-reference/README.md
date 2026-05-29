# Whoop MG / 5.0 — protocol + algorithm reference for the Calibrate iOS app

Hey Craig — reference material for adding Whoop MG / 5.0 support to Calibrate. Nothing in this folder runs inside your iOS app as-is; it's all material you'd port to Swift / CoreBluetooth.

## Story behind this

I built a self-hosted Whoop dashboard for personal use and figured out the MG-specific BLE quirks (notably the `EnableOpticalData` activation step that's required before realtime HR works) by capturing the official app's BLE traffic and validating empirically. I was about to PR this back to [bWanShiTong/openwhoop](https://github.com/bWanShiTong/openwhoop) when I realized **bWanShiTong already merged equivalent fixes** in PRs #23 and #26 — so I'm not the first to discover this, and the Rust side is now upstream-canonical.

What's still uniquely useful for **your iOS app** is the language-agnostic protocol writeup, the Python reference implementations that map more directly to Swift / CoreBluetooth than Rust does, and the algorithm reproductions (Strain / Recovery / Sleep Need) that aren't in openwhoop at all. That's what's in this folder.

Built on top of bWanShiTong's openwhoop. Independent discovery on the MG activation step, but upstream got there too. No attribution required, use whatever's useful, ignore what isn't.

## What's most valuable to you (read in this order)

1. **`PROTOCOL.md`** — the Whoop MG BLE protocol. UUIDs, frame format with byte-level diagrams, command table, and the **3-step live HR activation sequence** (`GetHello` → `EnableOpticalData` → `ToggleRealtimeHr`). This is the canonical reference. Read this first.

2. **`live_hr.py`** — the bleak (Python BLE) reference implementation of live HR. Demonstrates the 3-step activation sequence end-to-end. The `_frame_command` and `_parse_realtime_hr` functions are the closest you'll find to a Swift / CoreBluetooth port outline. Where this fails on the MG (`bpm = 0` forever) is the single most-common gotcha — see the `EnableOpticalData` comment.

3. **`bleak_sync.py`** — the bleak reference for **history sync** (pulling 24h of buffered HR + RR intervals from the band on demand). Mirrors openwhoop's `download-history` Rust flow. Useful as Swift port reference for the "user opens the app, we sync the last day from the band" path.

4. **`algorithms-research.md`** — heavy technical reference for reproducing Whoop's metrics from raw signals: Strain (Banister TRIMP → Borg log curve), Recovery (HRV-during-SWS-weighted), Sleep Need (verbatim from Whoop API schema), VO2max, Whoop Age, and Bevel-style biological age. Cites the peer-reviewed sources for each formula. Skip to the section you need.

## What's algorithm reproduction reference (Python, port to Swift)

- **`own_recovery.py`** — Recovery score (research doc §2). Backtested against ~825 days of WHOOP-API-computed scores, MAE ~7.8 pp.
- **`own_strain.py`** — Day-strain via Banister TRIMP → Borg log curve. Calibrates `trimp_at_21` against user's own history.
- **`own_sleep_need.py`** — Sleep Need = baseline + sleep_debt + recent_strain_addon + recent_nap_credit, per WHOOP API schema.

These are the Phase 1 deliverables from `algorithms-research.md`. Each one is small and self-contained. Port to Swift, calibrate against your user's history, ship.

## What you can probably skip

- **`whoop_api.py`** — OAuth + paginated backfill for the WHOOP developer API. Skip unless you also want to pull users' existing WHOOP-computed history via OAuth as a backfill source (worth considering — preserves continuity if they had a Whoop subscription previously). If you already have OAuth infrastructure for Apple Watch you can reuse the pattern.
- **`whoop_db.py`** — SQLite reader for the cached WHOOP API data. Skip; your stack will use CoreData or whatever.
- **`scoring.py`** — Percentile-baseline math. The "hybrid extractor" pattern (prefer API summary, fall back to local raw computation) is the only piece worth eyeballing. Skip the rest.
- **`requirements.txt` / `.env.example`** — Python deps and env-var template if you actually want to run any of this locally. Useless for iOS.

## On the Rust side (FYI)

If you want a working CLI binary to test against, **clone [bWanShiTong/openwhoop](https://github.com/bWanShiTong/openwhoop) directly** — it has full Whoop 3.0 / 4.0 / 5.0 / MG support as of PR #26 (May 2026), including the Windows BLE compat fixes, `GetHello`, and `EnableOpticalData`. No additional patches required. Build it, run `openwhoop download-history --whoop <YOUR_MAC>`, you'll get rows in `~/.openwhoop/db.sqlite` you can inspect.

## Pairing reminder

The MG (and likely the 5.0) has a hidden pair-mode gate. Standard "Add device" pairings produce an untrusted bond that fails `start_notify` on the custom service characteristics with `Insufficient Authentication`. To get a trusted bond: **tap the sensor face 5–10 times until the side LED flashes blue**, then pair within ~30 seconds. The official Whoop app never surfaces this step. Document this in your onboarding flow or users will be stuck.

## Questions / contributions

Open issues against this PR if anything's unclear. If you decode something new (e.g., the Labrador ECG/BP toggle commands 124/125/139 referenced in PROTOCOL.md — those are still undecoded as of writing), I'd love to know.

Use whatever's useful. Good luck with Calibrate.
