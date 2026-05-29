"""One-shot history sync from the Whoop MG into the openwhoop SQLite DB, via bleak.

Background: openwhoop's btleplug-based `download-history` is currently broken on
this Windows install ("Error: Not connected"). bleak handles the same connection
cleanly — see dashboard/live_hr.py for the proven live-HR pattern. This module
mirrors that pattern for the history-sync flow.

What it does (Flow B per PROTOCOL.md):

    connect -> subscribe(DATA_FROM_STRAP, CMD_FROM_STRAP, EVENTS_FROM_STRAP)
    -> write GetHello (cmd 145, [0x01])
    -> write GetDataRange (cmd 34, [])   waits CommandResponse w/ matching seq
    -> write SendHistoricalData (cmd 22, [])  waits CommandResponse
    -> loop:
         consume HistoricalData (PT 47) -> append HistoryReading
         consume Metadata (PT 49):
           cmd=1 HistoryStart    -> log batch begin
           cmd=2 HistoryEnd      -> write history_end(end_data), persist readings
           cmd=3 HistoryComplete -> break
    -> disconnect

The end-state is rows in `db.sqlite.heart_rate` that the existing dashboard scoring
(scoring.day_hrv / day_resting_hr / day_strain) reads from. No subprocess, no
WebSocket — just `await sync_history()`.

Designed for one-shot CLI use. The dashboard server doesn't import this module;
the user kicks a sync from a terminal when they want to pull buffered history.
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import struct
import time
import zlib
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional


# --- Protocol constants (Maverick / Gen5) ------------------------------------

WHOOP_SERVICE = "fd4b0001-cce1-4033-93ce-002d5875f58a"
CMD_TO_STRAP = "fd4b0002-cce1-4033-93ce-002d5875f58a"
CMD_FROM_STRAP = "fd4b0003-cce1-4033-93ce-002d5875f58a"
EVENTS_FROM_STRAP = "fd4b0004-cce1-4033-93ce-002d5875f58a"
DATA_FROM_STRAP = "fd4b0005-cce1-4033-93ce-002d5875f58a"

SOF = 0xAA

PACKET_TYPE_COMMAND = 35
PACKET_TYPE_COMMAND_RESPONSE = 36
PACKET_TYPE_HISTORICAL_DATA = 47
PACKET_TYPE_METADATA = 49

CMD_GET_HELLO = 145
CMD_GET_DATA_RANGE = 34
CMD_SEND_HISTORICAL_DATA = 22
CMD_HISTORICAL_DATA_RESULT = 23  # also known as history_end
CMD_ABORT_HISTORICAL_TRANSMITS = 20

METADATA_HISTORY_START = 1
METADATA_HISTORY_END = 2
METADATA_HISTORY_COMPLETE = 3

RESULT_FAILURE = 0
RESULT_SUCCESS = 1
RESULT_PENDING = 2
RESULT_UNSUPPORTED = 3


# --- Framing (mirrors live_hr.py._frame_command + Rust framed_packet_maverick)


def _crc16(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if (crc & 1) else (crc >> 1)
    return crc & 0xFFFF


def _crc32(data: bytes) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


def _frame_command(cmd: int, payload: bytes, seq: int = 0) -> bytes:
    """Build a Maverick command frame for cmd_to_strap (host -> strap)."""
    body = bytes([PACKET_TYPE_COMMAND, seq, cmd]) + payload
    pad = (-len(body)) % 4
    body += b"\x00" * pad
    length = len(body) + 4
    if length > 0xFFFF:
        raise ValueError("packet too long")
    header = bytes([SOF, 0x01, length & 0xFF, (length >> 8) & 0xFF, 0x00, 0x01])
    header_with_crc = header + struct.pack("<H", _crc16(header))
    return header_with_crc + body + struct.pack("<I", _crc32(body))


# --- Inbound packet parsing --------------------------------------------------


@dataclass
class _Packet:
    packet_type: int
    seq: int           # for HistoricalData this is the *version* byte
    cmd: int
    body: bytes        # payload after [PT, seq, cmd]
    raw: bytes = b""


def _parse_frame(frame: bytes) -> Optional[_Packet]:
    """Parse a single Maverick notification frame. Returns None if malformed.

    Layout: SOF | Flags | LenLE | DR | SR | CRC16LE(hdr) | padded_payload | CRC32LE.
    We don't validate CRC16/CRC32 strictly here — bleak has already verified
    the GATT integrity. If the frame doesn't have a recognized packet_type, the
    caller will skip it. Partial frames (payload shorter than declared length)
    are also returned as best-effort; v5 HistoricalData fits a single notification
    on MG empirically.
    """
    if len(frame) < 8:
        return None
    if frame[0] != SOF:
        return None
    length = int.from_bytes(frame[2:4], "little")
    payload_start = 8
    payload_end = payload_start + length
    if payload_end > len(frame):
        # Partial frame; return what we have so the caller can decide.
        body_bytes = frame[payload_start:]
        partial = True
    else:
        body_bytes = frame[payload_start:payload_end]
        partial = False
    # Last 4 bytes of the *complete* payload are CRC32 — strip if present.
    if not partial and len(body_bytes) >= 4:
        body_bytes = body_bytes[:-4]
    if len(body_bytes) < 3:
        return None
    pt = body_bytes[0]
    seq = body_bytes[1]
    cmd = body_bytes[2]
    return _Packet(packet_type=pt, seq=seq, cmd=cmd, body=bytes(body_bytes[3:]), raw=bytes(frame))


@dataclass
class _CommandResponse:
    cmd: int          # echoed command number
    origin_seq: int   # the seq we sent
    result: int       # 0=Failure, 1=Success, 2=Pending, 3=Unsupported
    body: bytes


def _decode_command_response(p: _Packet) -> Optional[_CommandResponse]:
    if p.packet_type != PACKET_TYPE_COMMAND_RESPONSE:
        return None
    # The PT body field starts with [origin_seq, result, ...body...].
    # In the Rust code: packet.data[0]=origin_seq, packet.data[1]=result, data[2..]=body.
    # In our parse: cmd byte is body[2] (mapped to .cmd field). The remaining
    # bytes (.body) are [origin_seq, result, ...rest...].
    if len(p.body) < 2:
        return None
    origin_seq = p.body[0]
    result = p.body[1]
    rest = bytes(p.body[2:])
    return _CommandResponse(cmd=p.cmd, origin_seq=origin_seq, result=result, body=rest)


@dataclass
class _DataRange:
    start: int
    end: int
    rollover: int
    distance: int


def _decode_data_range(resp: _CommandResponse) -> Optional[_DataRange]:
    if resp.cmd != CMD_GET_DATA_RANGE:
        return None
    if len(resp.body) < 25:
        return None
    try:
        start = int.from_bytes(resp.body[9:13], "little")
        end = int.from_bytes(resp.body[13:17], "little")
        rollover = int.from_bytes(resp.body[21:25], "little")
    except Exception:
        return None
    if start < end:
        distance = (start + max(0, rollover - end)) & 0xFFFFFFFF
    else:
        distance = (start - end) & 0xFFFFFFFF
    return _DataRange(start=start, end=end, rollover=rollover, distance=distance)


@dataclass
class _Metadata:
    cmd_type: int        # 1=Start, 2=End, 3=Complete
    unix: int
    end_data: bytes      # 8 bytes


def _decode_metadata(p: _Packet) -> Optional[_Metadata]:
    if p.packet_type != PACKET_TYPE_METADATA:
        return None
    # Rust parse_metadata_gen5:
    #   data.read_u32_le() -> unix
    #   data.read::<6>()   -> skip
    #   data.read::<4>()   -> i
    #   data.read::<4>()   -> j
    #   end_data = i + j
    if len(p.body) < 4 + 6 + 8:
        # Still report cmd_type — useful for HistoryComplete which carries no real end_data.
        unix = int.from_bytes(p.body[:4].ljust(4, b"\x00")[:4], "little") if len(p.body) >= 4 else 0
        return _Metadata(cmd_type=p.cmd, unix=unix, end_data=b"\x00" * 8)
    unix = int.from_bytes(p.body[0:4], "little")
    end_data = bytes(p.body[10:18])
    return _Metadata(cmd_type=p.cmd, unix=unix, end_data=end_data)


@dataclass
class _HistoryReading:
    unix_ms: int
    bpm: int
    rr: list[int]
    spo2: Optional[int] = None


def _decode_historical(p: _Packet) -> Optional[_HistoryReading]:
    """Decode a Gen5 HistoricalData packet. Version (p.seq) selects the layout.

    Supported in this implementation:
      v18 : the MG's primary format
      v7/v9 (generic) : older / fallback
      v12/v24 : Gen4-style DSP packets (rare on MG, but we try)
      v25/v26 : PIP batch packets — no BPM, return None (caller skips)
    """
    version = p.seq
    data = p.body

    if version in (25, 26):
        return None

    if len(data) >= 1188:
        # IMU mega-packet — not parsed in v1 (rarely emitted by passive sync).
        return None

    if version == 18 and len(data) >= 49:
        return _decode_v18(data)

    if version in (12, 24) and len(data) >= 77:
        return _decode_v12(data)

    return _decode_generic(data)


def _decode_v18(d: bytes) -> Optional[_HistoryReading]:
    """K=18 layout (MG primary). See parse_historical_packet_v18 in whoop_data.rs."""
    if len(d) < 49:
        return None
    # [0:4] seq counter (skip)
    # [4:8] unix seconds
    # [8:10] subseconds (skip)
    # [10] unknown
    # [11] bpm
    # [12:22] unknown
    # [22] rr_control (lower nibble = rr count)
    # [23:25] rr u16 LE
    # [25:48] sensor/accel/skip
    # [48] spo2 percentage
    unix_seconds = int.from_bytes(d[4:8], "little")
    bpm = d[11]
    rr_control = d[22]
    rr_count = rr_control & 0x0F
    rr_raw = int.from_bytes(d[23:25], "little")
    rr = [rr_raw] if rr_count >= 1 and rr_raw > 0 else []
    spo2 = d[48] if len(d) >= 49 else None
    return _HistoryReading(unix_ms=unix_seconds * 1000, bpm=bpm, rr=rr, spo2=spo2)


def _decode_v12(d: bytes) -> Optional[_HistoryReading]:
    """K=12/24 layout — Gen4-style with DSP sensor fields. See parse_historical_packet_v12."""
    if len(d) < 77:
        return None
    unix_seconds = int.from_bytes(d[4:8], "little")
    bpm = d[14]
    rr_count = d[15]
    rr: list[int] = []
    for i in range(min(rr_count, 4)):
        off = 16 + i * 2
        if off + 2 > len(d):
            break
        v = int.from_bytes(d[off:off + 2], "little")
        if v > 0:
            rr.append(v)
    return _HistoryReading(unix_ms=unix_seconds * 1000, bpm=bpm, rr=rr)


def _decode_generic(d: bytes) -> Optional[_HistoryReading]:
    """V7/V9/etc generic layout. See parse_historical_packet_generic."""
    if len(d) < 4 + 4 + 6 + 1 + 1 + 8:
        return None
    # [0:4] sequence
    # [4:8] unix seconds
    # [8:14] flags/sensors (skip)
    # [14] bpm
    # [15] rr_count
    # [16:24] up to 4 RR u16 LE
    unix_seconds = int.from_bytes(d[4:8], "little")
    bpm = d[14]
    rr_count = d[15]
    rr: list[int] = []
    for i in range(4):
        off = 16 + i * 2
        if off + 2 > len(d):
            break
        v = int.from_bytes(d[off:off + 2], "little")
        if v > 0:
            rr.append(v)
        if len(rr) >= rr_count:
            break
    if len(rr) != rr_count:
        return None  # malformed
    return _HistoryReading(unix_ms=unix_seconds * 1000, bpm=bpm, rr=rr)


# --- MAC + DB plumbing -------------------------------------------------------


def _resolve_whoop_mac() -> Optional[str]:
    """Find the band MAC: env WHOOP, then dashboard/.env, then ~/.openwhoop/.env."""
    val = os.environ.get("WHOOP")
    if val:
        return val
    for env in [Path(__file__).parent / ".env",
                Path(os.path.expanduser("~")) / ".openwhoop" / ".env"]:
        if env.exists():
            for line in env.read_text().splitlines():
                line = line.strip()
                if line.startswith("WHOOP="):
                    return line.split("=", 1)[1].strip()
    return None


def _default_db_path() -> Path:
    return Path(os.path.expanduser("~")) / ".openwhoop" / "db.sqlite"


def _write_readings(db_path: Path, readings: list[_HistoryReading]) -> int:
    """Insert readings into db.sqlite.heart_rate. Returns row count actually inserted.

    Skips rows with bpm=0 *and* no RR intervals (true tombstones); keeps the rest.
    Uses INSERT OR IGNORE on (time) to be re-run-safe... except `time` isn't a
    unique key in the schema. To be re-run-safe we'd want either a (time) unique
    index or a "have I seen this row" check. For v1 we just append; duplicates
    will accumulate on repeated runs. The caller can dedupe in SQL later if needed.
    """
    if not readings:
        return 0
    rows = []
    for r in readings:
        if r.bpm == 0 and not r.rr:
            continue
        ts = datetime.utcfromtimestamp(r.unix_ms / 1000.0).strftime("%Y-%m-%d %H:%M:%S")
        rr_str = ",".join(str(v) for v in r.rr) if r.rr else ""
        rows.append((r.bpm, ts, rr_str, None, None, None, 0, None, r.spo2, None))
    if not rows:
        return 0
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executemany(
            """
            INSERT INTO heart_rate
              (bpm, time, rr_intervals, activity, stress, imu_data, synced, sensor_data, spo2, skin_temp)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        conn.commit()
    finally:
        conn.close()
    return len(rows)


# --- Main sync function ------------------------------------------------------


@dataclass
class _SyncState:
    """Shared state between the bleak notification handler and the orchestrator."""
    inbox: asyncio.Queue = field(default_factory=asyncio.Queue)
    next_seq: int = 1   # start at 1; 0 is used by hello with no seq tracking

    def alloc_seq(self) -> int:
        s = self.next_seq
        self.next_seq = (self.next_seq + 1) & 0xFF
        if self.next_seq == 0:
            self.next_seq = 1   # avoid 0 to keep echoed origin_seq matchable
        return s


def _make_handler(state: _SyncState):
    def _on_notification(_handle: int, data: bytearray) -> None:
        pkt = _parse_frame(bytes(data))
        if pkt is None:
            return
        try:
            state.inbox.put_nowait(pkt)
        except asyncio.QueueFull:
            pass
    return _on_notification


async def _await_response(state: _SyncState, expected_cmd: int, expected_seq: int,
                          deadline: float,
                          stash: deque) -> _CommandResponse:
    """Drain inbox until we see a CommandResponse for (expected_cmd, expected_seq).

    Non-matching packets are stashed onto `stash` for the main loop to consume.
    Honors result=Pending: keeps waiting until a non-pending response arrives.
    """
    pending_response: Optional[_CommandResponse] = None
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if pending_response is not None:
                return pending_response
            raise TimeoutError(f"no response for cmd={expected_cmd} seq={expected_seq}")
        try:
            pkt = await asyncio.wait_for(state.inbox.get(), timeout=remaining)
        except asyncio.TimeoutError:
            if pending_response is not None:
                return pending_response
            raise TimeoutError(f"no response for cmd={expected_cmd} seq={expected_seq}")
        resp = _decode_command_response(pkt)
        if resp is None:
            stash.append(pkt)
            continue
        if resp.cmd == expected_cmd and resp.origin_seq == expected_seq:
            if resp.result == RESULT_PENDING:
                pending_response = resp
                continue
            return resp
        stash.append(pkt)


async def sync_history(
    mac: Optional[str] = None,
    db_path: Optional[Path] = None,
    overall_timeout_sec: float = 300.0,
    idle_timeout_sec: float = 15.0,
    command_timeout_sec: float = 10.0,
    flush_every: int = 200,
    verbose: bool = True,
) -> dict:
    """Pull all buffered history from the band into db.sqlite. Returns a result dict.

    Args:
        mac: band MAC address (defaults to env WHOOP or dashboard/.env).
        db_path: target SQLite (defaults to %USERPROFILE%/.openwhoop/db.sqlite).
        overall_timeout_sec: hard ceiling on the whole sync.
        idle_timeout_sec: time-without-packets that triggers "history empty" exit.
        command_timeout_sec: how long to wait for each command's CommandResponse.
        flush_every: write to DB every N pending readings (memory cap).
        verbose: print progress to stdout.

    Returns:
        dict with rows_inserted, batches, range info, duration_sec, error.
    """
    result: dict = {
        "rows_inserted": 0,
        "rows_decoded": 0,
        "batches": 0,
        "range": None,
        "duration_sec": 0.0,
        "error": None,
        "mac": None,
        "db_path": None,
        "history_complete": False,
    }

    mac = mac or _resolve_whoop_mac()
    if not mac:
        result["error"] = "no WHOOP MAC: set WHOOP env var or add to dashboard/.env"
        return result
    result["mac"] = mac

    db = db_path or _default_db_path()
    db.parent.mkdir(parents=True, exist_ok=True)
    result["db_path"] = str(db)

    try:
        from bleak import BleakClient, BleakScanner
    except ImportError:
        result["error"] = "bleak not installed (pip install bleak)"
        return result

    started = time.monotonic()
    overall_deadline = started + overall_timeout_sec

    state = _SyncState()
    handler = _make_handler(state)
    stash: deque = deque()
    pending_readings: list[_HistoryReading] = []

    def _log(msg: str) -> None:
        if verbose:
            print(msg, flush=True)

    _log(f"[bleak_sync] scanning for {mac}...")
    try:
        device = await BleakScanner.find_device_by_address(mac, timeout=10.0)
    except Exception as e:
        result["error"] = f"scan crashed: {e!r}"
        return result
    if device is None:
        result["error"] = f"band {mac} not found in 10s scan (out of range / asleep?)"
        return result

    _log(f"[bleak_sync] connecting to {device.name or mac}...")
    client = BleakClient(device, timeout=15.0)
    try:
        try:
            await client.connect()
        except Exception as e:
            result["error"] = f"connect failed: {e!r}"
            return result

        for char in (DATA_FROM_STRAP, CMD_FROM_STRAP, EVENTS_FROM_STRAP):
            try:
                await client.start_notify(char, handler)
            except Exception as e:
                # CMD_FROM_STRAP / EVENTS_FROM_STRAP failures are best-effort; only
                # DATA_FROM_STRAP is mandatory since HistoricalData arrives there.
                if char == DATA_FROM_STRAP:
                    result["error"] = f"subscribe DATA_FROM_STRAP failed: {e!r}"
                    return result
                _log(f"[bleak_sync] warning: subscribe {char[:8]}... failed: {e!r}")

        # GetHello: mandatory first command per session.
        _log("[bleak_sync] sending GetHello...")
        await client.write_gatt_char(
            CMD_TO_STRAP, _frame_command(CMD_GET_HELLO, b"\x01", seq=0), response=False,
        )
        await asyncio.sleep(0.3)

        # GetDataRange — best effort; just for the log + range info.
        gdr_seq = state.alloc_seq()
        await client.write_gatt_char(
            CMD_TO_STRAP,
            _frame_command(CMD_GET_DATA_RANGE, b"", seq=gdr_seq),
            response=False,
        )
        try:
            gdr_resp = await _await_response(
                state, CMD_GET_DATA_RANGE, gdr_seq,
                time.monotonic() + command_timeout_sec, stash,
            )
            range_info = _decode_data_range(gdr_resp)
            if range_info is not None:
                result["range"] = {
                    "start": range_info.start, "end": range_info.end,
                    "rollover": range_info.rollover, "distance": range_info.distance,
                }
                _log(f"[bleak_sync] data range: start={range_info.start} "
                     f"end={range_info.end} distance={range_info.distance}")
            else:
                _log(f"[bleak_sync] GetDataRange returned len={len(gdr_resp.body)} "
                     f"result={gdr_resp.result}")
        except TimeoutError as e:
            _log(f"[bleak_sync] GetDataRange warning: {e}")

        # SendHistoricalData — start the dump.
        send_seq = state.alloc_seq()
        _log("[bleak_sync] sending SendHistoricalData...")
        await client.write_gatt_char(
            CMD_TO_STRAP,
            _frame_command(CMD_SEND_HISTORICAL_DATA, b"", seq=send_seq),
            response=False,
        )
        try:
            send_resp = await _await_response(
                state, CMD_SEND_HISTORICAL_DATA, send_seq,
                time.monotonic() + command_timeout_sec, stash,
            )
        except TimeoutError as e:
            result["error"] = f"SendHistoricalData no response: {e}"
            return result
        if send_resp.result not in (RESULT_SUCCESS, RESULT_PENDING):
            result["error"] = (
                f"SendHistoricalData rejected: result={send_resp.result}"
            )
            return result

        # Main consume loop.
        last_packet_at = time.monotonic()
        saw_activity = False
        history_started = False
        while True:
            now = time.monotonic()
            if now >= overall_deadline:
                result["error"] = (
                    f"overall timeout ({overall_timeout_sec:.0f}s) — partial sync"
                )
                break

            # Grab from stash first, otherwise wait for new notification.
            if stash:
                pkt = stash.popleft()
            else:
                wait_for = min(idle_timeout_sec, overall_deadline - now)
                try:
                    pkt = await asyncio.wait_for(state.inbox.get(), timeout=wait_for)
                except asyncio.TimeoutError:
                    if not saw_activity:
                        _log("[bleak_sync] idle timeout before any historical packet; "
                             "treating as empty history")
                    else:
                        _log("[bleak_sync] idle timeout after activity — assuming end of stream")
                    break

            last_packet_at = time.monotonic()

            # CommandResponse: probably an ack we don't need to track; ignore.
            cresp = _decode_command_response(pkt)
            if cresp is not None:
                continue

            if pkt.packet_type == PACKET_TYPE_HISTORICAL_DATA:
                reading = _decode_historical(pkt)
                if reading is None:
                    continue
                saw_activity = True
                pending_readings.append(reading)
                result["rows_decoded"] += 1
                if len(pending_readings) >= flush_every:
                    inserted = _write_readings(db, pending_readings)
                    pending_readings = []
                    result["rows_inserted"] += inserted
                    _log(f"[bleak_sync] flushed {inserted} rows "
                         f"(total inserted={result['rows_inserted']})")
                continue

            if pkt.packet_type == PACKET_TYPE_METADATA:
                meta = _decode_metadata(pkt)
                if meta is None:
                    continue
                if meta.cmd_type == METADATA_HISTORY_START:
                    history_started = True
                    saw_activity = True
                    _log("[bleak_sync] HistoryStart")
                elif meta.cmd_type == METADATA_HISTORY_END:
                    saw_activity = True
                    result["batches"] += 1
                    if pending_readings:
                        inserted = _write_readings(db, pending_readings)
                        pending_readings = []
                        result["rows_inserted"] += inserted
                        _log(f"[bleak_sync] HistoryEnd batch — flushed {inserted} rows")
                    # Ack the end with end_data so the band moves to the next batch.
                    ack_seq = state.alloc_seq()
                    await client.write_gatt_char(
                        CMD_TO_STRAP,
                        _frame_command(
                            CMD_HISTORICAL_DATA_RESULT,
                            b"\x01" + meta.end_data,
                            seq=ack_seq,
                        ),
                        response=False,
                    )
                    # Don't strictly need to wait for the ack reply, but draining it
                    # keeps the inbox clean.
                    try:
                        await _await_response(
                            state, CMD_HISTORICAL_DATA_RESULT, ack_seq,
                            time.monotonic() + command_timeout_sec, stash,
                        )
                    except TimeoutError:
                        pass
                elif meta.cmd_type == METADATA_HISTORY_COMPLETE:
                    saw_activity = True
                    _log("[bleak_sync] HistoryComplete")
                    result["history_complete"] = True
                    break
                continue

            # Anything else — ignore.

        # Flush any trailing readings the band didn't ack with a HistoryEnd.
        if pending_readings:
            inserted = _write_readings(db, pending_readings)
            pending_readings = []
            result["rows_inserted"] += inserted

    except Exception as e:
        if result["error"] is None:
            result["error"] = f"sync crashed: {e!r}"
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass
        result["duration_sec"] = round(time.monotonic() - started, 2)

    return result


# --- CLI entry point ---------------------------------------------------------


async def _main() -> int:
    res = await sync_history()
    print()
    print("=" * 60)
    print(f"rows_inserted    : {res['rows_inserted']}")
    print(f"rows_decoded     : {res['rows_decoded']}")
    print(f"batches          : {res['batches']}")
    print(f"history_complete : {res['history_complete']}")
    print(f"range            : {res['range']}")
    print(f"duration_sec     : {res['duration_sec']}")
    print(f"error            : {res['error']}")
    print(f"mac              : {res['mac']}")
    print(f"db_path          : {res['db_path']}")
    return 0 if res["error"] is None else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main()))
