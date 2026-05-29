"""Live heart-rate streamer via bleak (no openwhoop subprocess).

Background:
    openwhoop's Windows btleplug-based connect path is currently broken
    ("Error: Not connected"). bleak connects to the same band reliably.
    This module re-implements the bits of the Whoop Maverick (Gen5) protocol
    we need for live HR streaming: GetHello + ToggleRealtimeHr commands and
    RealtimeData packet parsing.

    Protocol details re-derived from openwhoop's Rust source (whoop-packet
    crate). Test vectors borrowed from `maverick_3byte_command_aligns_to_4`
    to validate framing.

Architecture:
    bleak BleakClient (subscribed to DATA_FROM_STRAP)
        -> notification handler decodes frame -> RealtimeHr point
        -> _recent (deque) + each subscriber's asyncio.Queue
        -> WebSocket.send_json
"""

from __future__ import annotations

import asyncio
import os
import struct
import zlib
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

# --------------------------------------------------------------------------
# Protocol constants (Maverick / Gen5)
# --------------------------------------------------------------------------

WHOOP_SERVICE = "fd4b0001-cce1-4033-93ce-002d5875f58a"
CMD_TO_STRAP = "fd4b0002-cce1-4033-93ce-002d5875f58a"
CMD_FROM_STRAP = "fd4b0003-cce1-4033-93ce-002d5875f58a"
EVENTS_FROM_STRAP = "fd4b0004-cce1-4033-93ce-002d5875f58a"
DATA_FROM_STRAP = "fd4b0005-cce1-4033-93ce-002d5875f58a"

PACKET_TYPE_COMMAND = 35
PACKET_TYPE_REALTIME_DATA = 40

CMD_TOGGLE_REALTIME_HR = 3
CMD_ENABLE_OPTICAL_DATA = 107
CMD_GET_HELLO = 145

SOF = 0xAA


def _crc16(data: bytes) -> int:
    """Reflected CRC-16, polynomial 0xA001, init 0xFFFF. Matches openwhoop's crc16."""
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if (crc & 1) else (crc >> 1)
    return crc & 0xFFFF


def _crc32(data: bytes) -> int:
    """CRC-32/ISO-HDLC. Matches openwhoop's crc32 (which is the standard zlib one)."""
    return zlib.crc32(data) & 0xFFFFFFFF


def _frame_command(cmd: int, payload: bytes, seq: int = 0) -> bytes:
    """Build a Maverick command frame for cmd_to_strap.

    Layout: SOF | Flags | LenLE | DestRole | SrcRole | CRC16LE(hdr0..5)
            | PaddedPayload | CRC32LE(padded payload)
    Where PaddedPayload = [PacketType, Seq, Cmd, *payload] zero-padded to *4.
    Length field = len(padded payload) + 4 (the trailing CRC32).
    """
    body = bytes([PACKET_TYPE_COMMAND, seq, cmd]) + payload
    # Zero-pad to multiple of 4
    pad = (-len(body)) % 4
    body += b"\x00" * pad

    length = len(body) + 4  # +4 for trailing CRC32
    if length > 0xFFFF:
        raise ValueError("packet too long")

    header = bytes([SOF, 0x01, length & 0xFF, (length >> 8) & 0xFF, 0x00, 0x01])
    crc16 = _crc16(header)
    header_with_crc = header + struct.pack("<H", crc16)
    crc32 = _crc32(body)
    return header_with_crc + body + struct.pack("<I", crc32)


def _parse_realtime_hr(frame: bytes) -> tuple[int, int] | None:
    """Parse a notification frame from DATA_FROM_STRAP. Returns (unix_ts, bpm) or None.

    Notification frames have the same Maverick layout. The header is 8 bytes,
    payload starts at offset 8, ends 4 bytes before frame end (CRC32 trailer).
    Inside the payload: [PacketType, Seq, Cmd, ...data]. For RealtimeData, the
    cmd byte is the low byte of a u32-LE unix timestamp, the next 3 data bytes
    complete it, then 2 sub-second bytes (ignored), then 1 bpm byte.
    """
    if len(frame) < 8 + 3 + 4:
        return None
    if frame[0] != SOF:
        return None
    length = int.from_bytes(frame[2:4], "little")
    payload_start = 8
    payload_end = payload_start + length - 4  # trailing CRC32
    if payload_end > len(frame):
        return None
    if len(frame) < payload_start + length:
        return None
    body = frame[payload_start:payload_end]
    if len(body) < 3:
        return None
    packet_type = body[0]
    if packet_type != PACKET_TYPE_REALTIME_DATA:
        return None
    # body[1] = seq
    ts0 = body[2]  # cmd byte = ts0
    data = body[3:]
    if len(data) < 6:
        return None
    ts1, ts2, ts3 = data[0], data[1], data[2]
    unix_ts = ts0 | (ts1 << 8) | (ts2 << 16) | (ts3 << 24)
    # data[3:5] = sub_seconds, ignored
    bpm = data[5]
    return unix_ts, bpm


# --------------------------------------------------------------------------
# Module state
# --------------------------------------------------------------------------

_client = None  # bleak.BleakClient
_task: asyncio.Task | None = None
_subscribers: set[asyncio.Queue] = set()
_recent: deque = deque(maxlen=1200)  # ~20 min at 1 sample/sec
_last_error: str | None = None
_mac: str | None = None


def is_running() -> bool:
    return _client is not None and getattr(_client, "is_connected", False)


def status() -> dict:
    return {
        "running": is_running(),
        "subscribers": len(_subscribers),
        "buffered_points": len(_recent),
        "last_error": _last_error,
        "backend": "bleak",
        "mac": _mac,
    }


def recent_points() -> list[dict]:
    return list(_recent)


def subscribe() -> asyncio.Queue:
    q: asyncio.Queue = asyncio.Queue(maxsize=64)
    _subscribers.add(q)
    return q


def unsubscribe(q: asyncio.Queue) -> None:
    _subscribers.discard(q)


def _resolve_whoop_mac() -> str | None:
    val = os.environ.get("WHOOP")
    if val:
        return val
    env_file = Path(os.path.expanduser("~")) / ".openwhoop" / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if line.startswith("WHOOP="):
                return line.split("=", 1)[1].strip()
    return None


# --------------------------------------------------------------------------
# Lifecycle
# --------------------------------------------------------------------------

async def start() -> dict:
    """Connect via bleak and start streaming. No-op if already running."""
    global _client, _task, _last_error, _mac

    if is_running():
        return {"started": False, "reason": "already running"}

    mac = _resolve_whoop_mac()
    if not mac:
        _last_error = "no WHOOP MAC: set WHOOP env var or run `openwhoop set-whoop <mac>`"
        return {"started": False, "reason": _last_error}

    try:
        from bleak import BleakClient, BleakScanner
    except ImportError:
        _last_error = "bleak not installed in this venv (pip install bleak)"
        return {"started": False, "reason": _last_error}

    _last_error = None
    _mac = mac

    # Resolve the device, then connect and subscribe.
    try:
        device = await BleakScanner.find_device_by_address(mac, timeout=8.0)
        if device is None:
            _last_error = f"band {mac} not found in 8s scan (out of range / asleep?)"
            return {"started": False, "reason": _last_error}

        client = BleakClient(device, timeout=12.0)
        await client.connect()
        if not client.is_connected:
            _last_error = "BleakClient.connect() returned but is_connected is false"
            return {"started": False, "reason": _last_error}

        _client = client
        _task = asyncio.create_task(_run_stream())
        return {"started": True, "mac": mac, "backend": "bleak"}
    except Exception as e:
        _last_error = f"connect failed: {e!r}"
        # Best-effort cleanup
        try:
            if _client is not None:
                await _client.disconnect()
        except Exception:
            pass
        _client = None
        return {"started": False, "reason": _last_error}


async def stop() -> dict:
    """Tell the band to stop streaming, then disconnect."""
    global _client, _task, _last_error

    if not is_running():
        return {"stopped": False, "reason": "not running"}

    client = _client
    try:
        # Stop realtime HR emission, then turn the optical sensor off so the
        # band can return to its autonomous power-saving state on next disconnect.
        await client.write_gatt_char(
            CMD_TO_STRAP,
            _frame_command(CMD_TOGGLE_REALTIME_HR, b"\x00"),
            response=False,
        )
        await client.write_gatt_char(
            CMD_TO_STRAP,
            _frame_command(CMD_ENABLE_OPTICAL_DATA, b"\x01\x00"),
            response=False,
        )
    except Exception as e:
        _last_error = f"shutdown commands failed: {e!r}"

    try:
        await client.disconnect()
    except Exception as e:
        _last_error = (_last_error or "") + f" disconnect failed: {e!r}"

    if _task and not _task.done():
        _task.cancel()
        try:
            await _task
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

    _client = None
    _task = None
    # Notify subscribers so the UI updates immediately
    _broadcast({"type": "status", "running": False, "last_error": _last_error})
    return {"stopped": True}


# --------------------------------------------------------------------------
# Internal: stream task
# --------------------------------------------------------------------------

def _broadcast(msg: dict) -> None:
    for q in list(_subscribers):
        try:
            q.put_nowait(msg)
        except asyncio.QueueFull:
            try:
                q.get_nowait()
                q.put_nowait(msg)
            except asyncio.QueueEmpty:
                pass


def _on_data_notification(_handle: int, data: bytearray) -> None:
    parsed = _parse_realtime_hr(bytes(data))
    if parsed is None:
        return
    unix_ts, bpm = parsed
    # Whoop sends band-local unix timestamps; convert to UTC iso for the client.
    t_local = datetime.fromtimestamp(unix_ts).strftime("%H:%M:%S")
    point = {
        "t": t_local,
        "bpm": int(bpm),
        "ts": datetime.now(timezone.utc).isoformat(),
        "unix": int(unix_ts),
    }
    _recent.append(point)
    _broadcast({"type": "point", **point})


async def _run_stream() -> None:
    """Subscribe + send GetHello + toggle realtime HR on; keep the connection alive."""
    global _last_error
    client = _client
    assert client is not None
    try:
        await client.start_notify(DATA_FROM_STRAP, _on_data_notification)
        # Some firmware revisions also dump RealtimeData onto CMD_FROM_STRAP — subscribe
        # there too as a belt-and-braces measure. Failure is fine.
        try:
            await client.start_notify(CMD_FROM_STRAP, _on_data_notification)
        except Exception:
            pass

        # The MG ignores commands until it has received GetHello on this session.
        await client.write_gatt_char(
            CMD_TO_STRAP,
            _frame_command(CMD_GET_HELLO, b"\x01"),
            response=False,
        )
        await asyncio.sleep(0.3)

        # Critical: when a BLE host connects, the band turns off its autonomous
        # optical sensor and waits for the host to enable it explicitly. Without
        # this step ToggleRealtimeHr emits packets but bpm is always 0 — the
        # sensor isn't running. Payload `[0x01, 0x01]` (revision byte, enable).
        await client.write_gatt_char(
            CMD_TO_STRAP,
            _frame_command(CMD_ENABLE_OPTICAL_DATA, b"\x01\x01"),
            response=False,
        )
        # Sensor warm-up — band needs ~2-3s to lock onto the pulse after enable
        await asyncio.sleep(2.0)

        await client.write_gatt_char(
            CMD_TO_STRAP,
            _frame_command(CMD_TOGGLE_REALTIME_HR, b"\x01"),
            response=False,
        )

        _broadcast({"type": "status", "running": True, "last_error": None})

        # Idle until cancelled or disconnected
        while True:
            await asyncio.sleep(2.0)
            if not client.is_connected:
                _last_error = "band disconnected"
                break
    except asyncio.CancelledError:
        raise
    except Exception as e:
        _last_error = f"stream task crashed: {e!r}"
    finally:
        # Don't disconnect here — stop() handles it. We just exit the task.
        _broadcast({"type": "status", "running": False, "last_error": _last_error})
