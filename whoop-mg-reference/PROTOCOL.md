# Whoop MG / 5.0 (Maverick) BLE Protocol

The canonical reference for the Whoop band's BLE protocol as we've decoded it. Every claim here is either grounded in the patched openwhoop source, the Saga HCI capture (`btsnoop_hci.log`), or verified empirically against the user's band MAC `XX:XX:XX:XX:XX:XX`.

Scope: **Whoop MG (Gen5 / Maverick).** Gen4 details differ in subtle ways (different framing CRC, different cmd codes for some operations) — not the focus here.

## Quick reference

If you only read one section:

| Want to | How |
|---|---|
| Pair fresh from a new central | Tap the sensor face **5-10 times** until side LED flashes **blue**. Then add via standard BT pairing within 30s. Skipping the tap gives an "untrusted" bond that fails on subscribes. |
| Connect & talk | After connect, **first** write `GetHello` (cmd 145, payload `[0x01]`) to `cmd_to_strap`. The band ignores all other commands until this is received once per session. |
| Get realtime HR | After GetHello, **write `EnableOpticalData` then wait 2-3s then write `ToggleRealtimeHr(on)`**. Skip the EnableOpticalData step and packets flow with `bpm = 0`. |
| Pull buffered history | Send `GetDataRange` → `SendHistoricalData` → consume HistoricalData packets until `HistoricalDataResult` acks. |
| Stop streaming | Write `ToggleRealtimeHr(off)`, then `EnableOpticalData(off)` so the band can return to autonomous mode on disconnect. |

## BLE topology

The MG advertises **only the standard Heart Rate service** (`0x180D`) in its BLE advertisement payload. Its custom service is **hidden from advertisements** but appears after GATT discovery once connected.

### Service & characteristic UUIDs (Gen5)

| Name | UUID | Properties |
|---|---|---|
| Service | `fd4b0001-cce1-4033-93ce-002d5875f58a` | — |
| `cmd_to_strap` | `fd4b0002-cce1-4033-93ce-002d5875f58a` | write, write-without-response |
| `cmd_from_strap` | `fd4b0003-cce1-4033-93ce-002d5875f58a` | notify |
| `events_from_strap` | `fd4b0004-cce1-4033-93ce-002d5875f58a` | notify |
| `data_from_strap` | `fd4b0005-cce1-4033-93ce-002d5875f58a` | notify |
| `memfault` | `fd4b0007-cce1-4033-93ce-002d5875f58a` | notify |

All notify chars use the standard CCCD (`0x2902`) for subscribe.

### Standard heart rate service

The MG also exposes the standard BLE HR profile, but as of testing it does **not** populate the HR measurement characteristic with usable data. Treat the standard profile as decoy. Real HR comes through `data_from_strap` after the activation dance below.

## Pairing and trust levels

Critical and undocumented by Whoop: **bonds come in two flavors.**

- **Untrusted bond** — what you get from Windows "Add a device" or any BLE central pairing without a user gesture on the band. The bond completes. Connection works. GATT discovery works. But every subscribe to a `fd4b00XX` notify char fails with `GATT Protocol Error: Insufficient Authentication` (GATT 0x05).
- **Trusted bond** — what you get when pairing happens during the band's user-confirmed pair window. Subscribes succeed. Commands work.

### Triggering pair mode (the tap gesture)

To enter pair mode for ~30 seconds:

1. Tap the **sensor face** (underside, where the green LED lives) rapidly **5-10 times**
2. The **side LED flashes blue** when pair mode is open
3. Within 30s, perform a fresh BT pairing from the new central
4. Pairing completes as **LE Legacy Just Works** (no MITM protection, no LE Secure Connections — security is firmware-gated, not crypto-gated)

The official Whoop app never surfaces this step because in the official flow the band ships pre-paired to your phone. Sources confirming this: HCI capture from the user's Solana Saga V2 running the official Whoop app showed 9 failed pair attempts (each producing "untrusted" bonds that failed on subscribes), then 1 successful pair *after* the tap gesture (subscribes succeeded immediately).

### Bond persistence

Trusted bonds survive disconnect/reconnect cycles. They do not necessarily survive a host-side Bluetooth restart on Windows — empirically, restarting the Windows BT stack can demote a bond back to "untrusted" without removing it from the device list. If you see `Insufficient Authentication` after a BT restart, unpair and re-pair with the tap gesture.

## Session lifecycle

Order matters. The band silently no-ops out-of-order commands.

```
1. central.connect()
2. central.discover_services()
3. central.subscribe(data_from_strap)
4. central.subscribe(cmd_from_strap)            # optional but recommended
5. central.subscribe(events_from_strap)         # optional, for wrist on/off etc.
6. central.write(cmd_to_strap, GetHello)        # MANDATORY before any other command
7. (wait ~200ms for the band to process)
8. ... mode-specific commands ...
9. central.disconnect()
```

If step 6 is skipped, the band emits no command responses, accepts no commands, and the host eventually times out. `openwhoop`'s master branch had this bug — it skipped GetHello, causing every `download-history` attempt to silently fail. The patched fork sends it.

## The two operating modes

The band's biggest "huh" behavior: when a BLE host is connected, the band's **autonomous sensing stops**. The green optical LED turns off. The band waits for the host to direct it.

This is by design — it's how Whoop achieves 5-day battery life on a tiny cell. The band assumes that if a host is talking to it, the host has its own ideas about what to sense.

This gives two operating modes for any client (official app, this dashboard, future iOS port):

### Passive mode

- Most of the time. Probably 99% for the official Whoop app.
- BLE is **disconnected.**
- The band runs its own sensors autonomously: HR every few seconds, HRV during sleep, SpO2/skin temp periodic, IMU continuous, activity recognition continuous.
- Data is buffered in the band's internal flash (~24h capacity per HANDOFF observation).
- Host connects briefly when it wants to sync: GetHello → GetDataRange → SendHistoricalData → consume HistoricalData packets → disconnect.

### Live mode

- Active BLE connection held open.
- Host enables specific sensors: `EnableOpticalData` for the green optical (HR), `ToggleLabradorDataGeneration` for the ECG/BP sensor (not yet decoded), etc.
- Band emits realtime data packets at ~1Hz.
- High power draw on both sides. Green LED visibly on.
- Used during workouts, live widgets, the strength trainer feature.

**Implication for the iOS port:** mirror this exactly. Default to passive mode + occasional sync. Only enter live mode during explicit user-initiated flows (workouts, live HR widget). iOS background BLE permissions make this the only viable architecture anyway.

## Frame format (Maverick / Gen5)

Every BLE write to `cmd_to_strap` and every notification from `data_from_strap` / `cmd_from_strap` follows the same layout.

### Outbound (host → strap)

```
Byte  0  1  2  3  4  5  6  7  8  9  10 ...                         N-4 N-3 N-2 N-1
     +--+--+--+--+--+--+--+--+--+--+--+- ... +--+--+--+--+--+--+--+--+--+--+--+--+
     |SF|FL| Len LE  |DR|SR| CRC16 LE  | Pad Payload (multiple of 4)| CRC32 LE  |
     +--+--+--+--+--+--+--+--+--+--+--+- ... +--+--+--+--+--+--+--+--+--+--+--+--+

  SF       = SOF, always 0xAA
  FL       = Flags, always 0x01 for current firmware
  Len      = Length of padded payload + 4 (for trailing CRC32), u16 LE
  DR/SR    = DestRole / SrcRole. Outbound (host→strap) = 0x00, 0x01.
  CRC16    = CRC of header bytes [0..6], u16 LE.
             Polynomial 0xA001 (Modbus-style reflected), init 0xFFFF, no final XOR.
  Payload  = [PacketType u8] [Seq u8] [Cmd u8] [...data...]
             Zero-padded at the END to the next 4-byte boundary.
  CRC32    = CRC of the padded payload, u32 LE.
             Standard ISO-HDLC (poly 0xEDB88320, init 0xFFFFFFFF, final inversion).
             Identical to Python's zlib.crc32().
```

### Inbound (strap → host)

Identical structure, with `DR/SR = 0x01, 0x00` (roles reversed).

### Test vector

PacketType = `Command(35)`, seq = 1, cmd = 34 (GetDataRange), empty data.

Expected frame (16 bytes):

```
aa 01 08 00 01 00 22 e1  23 01 22 00  db f3 b3 35
```

Breakdown:
- `aa` SOF
- `01` Flags
- `08 00` Length = 8 (4 bytes padded payload + 4 CRC32)
- `01 00` host→strap roles (note: outbound puts DR before SR; in this test the high-level enum encodes that as 0x00 dest + 0x01 src — but the raw byte order in the frame is `01 00` because the test vector predates a role-byte convention swap. Reproduce the test vector by computing CRC16 over the first 6 bytes exactly as printed.)
- `22 e1` CRC16
- `23 01 22 00` Padded payload: `[PacketType=35, seq=1, cmd=34, pad=0x00]`
- `db f3 b3 35` CRC32 of the padded payload

The Python implementation in [`dashboard/live_hr.py`](dashboard/live_hr.py) (`_frame_command`) reproduces this byte-for-byte. Use it as a reference if you're porting to Swift / Kotlin / TS.

## Packet types

Defined in `openwhoop/src/openwhoop-codec/src/constants.rs` enum `PacketType`.

| Code | Name | Direction | Notes |
|---|---|---|---|
| 35 (0x23) | Command | outbound | Host issues a command. |
| 36 (0x24) | CommandResponse | inbound | Band acks a command. |
| 40 (0x28) | RealtimeData | inbound | Live HR samples while in Live mode. |
| 43 (0x2B) | RealtimeRawData | inbound | Raw sensor stream. Used during raw data capture flows. |
| 47 (0x2F) | HistoricalData | inbound | Buffered historical records during sync. |
| 48 (0x30) | Event | inbound | State-change events (wrist on/off, charging, etc.). |
| 49 (0x31) | Metadata | inbound | History-sync markers (start/end/complete). |
| 50 (0x32) | ConsoleLogs | inbound | Firmware console logs. Verbose, mostly debug. |
| 51 (0x33) | RealtimeImuDataStream | inbound | Live accelerometer stream. |
| 52 (0x34) | HistoricalImuDataStream | inbound | Buffered IMU. |
| 53-56 | (puffin / battery-pack variants) | inbound | Less common. |

## Command codes

These are the codes we've verified or used. Full list lives in `openwhoop/src/openwhoop-codec/src/constants.rs` enum `CommandNumber`.

### Verified working on MG (Gen5)

| Code | Name | Payload | Effect |
|---|---|---|---|
| 1 | LinkValid | — | Heartbeat? Not used in current flows. |
| 3 | ToggleRealtimeHr | `[0x01]` on / `[0x00]` off | Starts/stops `RealtimeData` packet emission. **Requires `EnableOpticalData` first** or bpm is always 0. |
| 7 | ReportVersionInfo | `[0x00]` | Band replies with firmware version (Harvard + Boylston). |
| 11 | GetClock | — | Get band's UNIX time. |
| 22 | SendHistoricalData | — | Start dumping buffered history. |
| 23 | HistoricalDataResult | — | Band sends this as "all done" ack. |
| 26 | GetBatteryLevel | — | Band replies with battery percent. |
| 34 | GetDataRange | — | Returns `[first_id, last_id]` of buffered history. |
| 67 | GetAlarmTime | — | Get configured alarm. |
| 107 | EnableOpticalData | `[0x01, 0x01]` on / `[0x01, 0x00]` off | **Required for live HR.** Turns on the green optical sensor. Wait ~2-3s after enabling for sensor lock-on. The leading `0x01` byte is a revision/channel selector. |
| 145 | GetHello | `[0x01]` | **MANDATORY first command per session.** Unlocks the command interface. |

### Mentioned in openwhoop but not yet verified on MG

| Code | Name | Why interesting |
|---|---|---|
| 33 | (Event) BleRealtimeHrOn | This is actually an **EventNumber** the band sends, not a command. Confused naming. |
| 35 | GetHelloHarvard | Older Harvard-era equivalent of GetHello (cmd 145). MG ignores. |
| 81 / 82 | StartRawData / StopRawData | Toggle raw sensor capture. Larger packet volume. |
| 96 / 97 | EnterHighFreqSync / ExitHighFreqSync | Switches the connection into a higher-throughput mode for history sync. The official app uses this during initial backfills. |
| 105 / 106 | ToggleImuModeHistorical / ToggleImuMode | Toggle accelerometer logging. |
| 124 | **ToggleLabradorDataGeneration** | The MG-specific medical-grade ("Labrador") sensor. Likely the ECG/BP unlock entry point. **Not decoded.** Subject of the Stage D-spike per [ROADMAP.md](ROADMAP.md). |
| 125 | **ToggleLabradorRawSave** | Companion to 124. Probably enables saving raw Labrador frames to flash. |
| 139 | **ToggleLabradorFiltered** | Filtered Labrador output. |
| 153 / 154 | TogglePersistentR20 / R21 | Persistent versions of toggles 20/21. Unknown payload effects. |

### Events (inbound, on `events_from_strap`)

The full list lives in `EventNumber`. Useful ones:

| Code | Name | Meaning |
|---|---|---|
| 9 / 10 | WristOn / WristOff | Band detected (un)wrist event. |
| 7 / 8 | ChargingOn / ChargingOff | Plugged in / unplugged. |
| 11 / 12 | BleConnectionUp / Down | Self-reported BLE state changes. |
| 14 | DoubleTap | User tapped the sensor face twice. Custom UX hook. |
| 18 | PairingMode | Band entered pair mode (after the tap gesture). |
| 23 | BleBonded | Bond established. |
| 33 / 34 | BleRealtimeHrOn / Off | Band acknowledged HR streaming toggle. Confirmation of our command. |

## Inbound packet shapes

### RealtimeData (PacketType 40)

Body (after stripping frame header + CRC32):

```
Byte:  0     1     2-5             6-7          8         9-19
       PT    Seq   UNIX ts u32 LE  Sub-seconds  BPM u8    Reserved / future fields
       =40
```

- **PT** = 40 (PacketType.RealtimeData)
- **Seq** = sequence counter, increments per packet
- **UNIX ts** is split: byte 2 is the *cmd* slot in the generic packet shape, but for RealtimeData it's actually `ts0` (low byte of a u32-LE unix timestamp). Bytes 3-5 complete the timestamp. Decode as `(body[2] | body[3]<<8 | body[4]<<16 | body[5]<<24)`.
- **Sub-seconds** are 2 bytes after the timestamp. Ignored by current parsers.
- **BPM** is a u8 at offset 8. Range observed: 0 (sensor off / no skin contact) up to band's max measurable HR.

Total RealtimeData body length is 20 bytes (verified). The trailing bytes 9-19 are mostly zero in observed packets with one byte (offset 18) consistently 0x01. Hypothesis: those bytes carry SpO2 / skin temp / sensor confidence values when other sensors are enabled. Unverified.

### CommandResponse (PacketType 36)

Body:

```
Byte:  0     1     2          3-?           ?
       PT    Seq   Echoed     Response      Status?
       =36         cmd        payload
```

`parse_command_response` in openwhoop-codec is generic — it returns the entire body as-is, dispatched by the echoed cmd byte. For known cmds (e.g., `ReportVersionInfo`), there are specialized parsers.

### Event (PacketType 48)

Body:

```
Byte:  0     1     2            3       4-7
       PT    Seq   Reserved     Event   UNIX ts u32 LE
       =48                      cmd
```

Event-specific data may follow byte 7.

### Metadata (PacketType 49)

Used during history sync to mark boundaries:

- `MetadataType.HistoryStart = 1` — begin of a batch
- `MetadataType.HistoryEnd = 2` — end of a batch
- `MetadataType.HistoryComplete = 3` — entire sync done

### HistoricalData (PacketType 47)

Per-second sensor record. Schema differs slightly between Gen4 and Gen5 — Gen5 records include additional fields (SpO2, skin temp, RR intervals). See `parse_historical_packet_v5` in openwhoop-codec for the field layout. This is what `download-history` produces and what populates `db.sqlite`'s `heart_rate` table.

## Verified flows

### Flow A — Live HR streaming (Stage B1)

```
1. Connect, discover services
2. Subscribe data_from_strap        (notify)
3. Subscribe cmd_from_strap         (notify, optional)
4. Write GetHello (cmd 145, payload [0x01])
5. Wait ~300ms
6. Write EnableOpticalData (cmd 107, payload [0x01, 0x01])
7. Wait ~2000-3000ms for the optical sensor to lock onto pulse
8. Write ToggleRealtimeHr (cmd 3, payload [0x01])
9. Consume RealtimeData notifications at ~1 Hz; parse bpm from body[8].
10. To stop:
   - Write ToggleRealtimeHr (cmd 3, payload [0x00])
   - Write EnableOpticalData (cmd 107, payload [0x01, 0x00])
   - Disconnect
```

Implemented in [`dashboard/live_hr.py`](dashboard/live_hr.py).

### Flow B — History sync (download-history)

```
1. Connect, discover services
2. Subscribe data_from_strap, cmd_from_strap, events_from_strap, memfault
3. Write GetHello
4. Write GetDataRange (cmd 34, no payload)
5. Receive CommandResponse with [first_id, last_id]
6. Optionally write EnterHighFreqSync (cmd 96) for larger backfills
7. Write SendHistoricalData (cmd 22, no payload)
8. Consume HistoricalData packets until HistoricalDataResult (cmd 23) ack arrives
9. (openwhoop bug: master treats the ack as "wait for more" and idle-times out)
10. Write AbortHistoricalTransmits (cmd 20) if needed to cleanly stop
11. Disconnect
```

Implemented in the patched openwhoop Rust binary at `openwhoop/target/release/openwhoop.exe download-history`. Note: known issue — currently broken on this Windows install (returns "Error: Not connected" before subscribes complete) for reasons we haven't fully isolated. bleak does not have this problem.

## Platform-specific gotchas (Windows)

These are real, painful, and hard to find online.

### "Connected" in Settings != usable BLE link

Windows BT Settings has at least three states for a paired device: "Not connected" (paired, no link), "Connected" (an OS-level link exists but may not be GATT-ready), and a phantom in-between state that prevents fresh connects from succeeding. The phantom state surfaces as `BleakError: Not connected` on every GATT operation despite `is_connected` returning true.

**Recovery:** Toggle Bluetooth off and on in Settings (5 seconds between). This usually demotes the bond to "untrusted" though, so you'll then need to:
1. Remove the device from Settings
2. Tap-to-pair on the band
3. Re-add via Settings

### `is_connected` lies (briefly)

Bleak's `client.is_connected` on Windows can return `False` for ~1-2 seconds after `await client.connect()` returns. The connection IS up — `discover_services()` works, `start_notify()` works. Don't gate on `is_connected` for the first read. Wait or just try the operation and catch the exception.

### btleplug (Rust BLE) is fragile here too

The patched openwhoop has a known idempotency issue with `peripheral.connect()` on WinRT (HRESULT 0x80000013 "The object has been closed" on double-connect). Current patch checks `is_connected()` before connecting — but if WinRT reports stale `true` (see previous bullet), the patched code skips the actual connect and fails on the first subscribe. bleak handles this differently and is more reliable on Windows right now.

### `$HOME` is unset

openwhoop reads `$HOME` to find its config dir. Windows shells don't set `$HOME` by default. Workaround: `$env:HOME = $env:USERPROFILE` before invoking openwhoop. The dashboard's `live_hr.py` does this automatically via `os.environ`.

## Known unknowns

- **Labrador sensor activation sequence** — commands 124, 125, 139 are the entry points for the MG-specific ECG/BP hardware. We don't know the payload formats, the corresponding inbound packet types, or the data parsing. The Saga HCI capture (`btsnoop_hci.log`) almost certainly contains the official app driving these commands, but we haven't traced them yet. Stage D-spike per ROADMAP.
- **What the trailing bytes in RealtimeData actually mean** — bytes 9-17 in the body are mostly zero. Possibly SpO2, skin temp, motion, sensor-confidence fields that are populated when additional sensors are enabled.
- **HighFreqSync bandwidth** — when `EnterHighFreqSync` is active, throughput goes up but we don't know by how much or what the connection parameter changes are.
- **Whether the band supports >1 simultaneous BLE connection** — empirically iPhone + Windows coexisted during a history sync, but a continuous live stream from one might block the other.
- **The exact firmware-level rule for "trusted" bond demotion** — what specifically marks a bond as untrusted after a BT restart, vs. surviving. Pattern is reproducible but cause is unclear.

## How we know what we know

- **openwhoop Rust source** (forked + patched at `openwhoop/`). Reliable for frame format, CRCs, packet shapes, command code names. Less reliable for whether a command works on MG vs Gen4 — some paths are Gen4-only.
- **HCI capture from Solana Saga V2** running the official Whoop app (`btsnoop_hci.log`, 2.1 MB). Truth source for what the official app actually sends. Open in Wireshark with the Bluetooth dissector to follow specific exchanges.
- **Empirical testing against MAC `XX:XX:XX:XX:XX:XX`** during this session. Marked "verified" in tables above.

When in doubt, run a fresh HCI capture of the official app driving the flow you care about, then diff against openwhoop's encoding of the same flow.

## File pointers

- `openwhoop/src/openwhoop-codec/src/constants.rs` — full enums (CommandNumber, EventNumber, PacketType, MetadataType)
- `openwhoop/src/openwhoop-codec/src/packet.rs` — frame format, CRC16, CRC32, framed_packet_maverick
- `openwhoop/src/openwhoop-codec/src/packet_implementations.rs` — command packet builders
- `openwhoop/src/openwhoop-codec/src/whoop_data.rs` — inbound packet parsers
- `openwhoop/src/openwhoop/src/device.rs` — connect / subscribe / initialize (GetHello) / stream_hr Rust path
- `dashboard/live_hr.py` — Python (bleak) implementation of the live HR flow, reference for non-Rust ports
- `btsnoop_hci.log` — Saga HCI capture, the protocol bible
- `HANDOFF.md` — May 12 session state, includes the original tap-to-pair + GetHello discoveries
