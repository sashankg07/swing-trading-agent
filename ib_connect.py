"""
Shared IB Gateway / TWS connection with port auto-detection.

IB Gateway live often listens on 4001; paper on 4002. TWS uses 7496/7497.
restart.sh historically defaulted to 7496, which fails when Gateway is on 4001.
"""

from __future__ import annotations

import asyncio
import json
import socket
from datetime import datetime
from pathlib import Path

from ib_insync import IB

from config import IB_HOST, IB_PORT

_CONN_PATH = Path(__file__).resolve().parent / "data" / "ib_connection.json"
_STANDARD_PORTS = (4001, 4002, 4004, 7496, 7497)


def _ensure_event_loop() -> None:
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())


def _load_persisted_port() -> int | None:
    try:
        if not _CONN_PATH.exists():
            return None
        raw = json.loads(_CONN_PATH.read_text(encoding="utf-8"))
        port = int(raw.get("port", 0))
        return port if port > 0 else None
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        return None


def _persist_port(port: int) -> None:
    try:
        _CONN_PATH.parent.mkdir(parents=True, exist_ok=True)
        _CONN_PATH.write_text(
            json.dumps(
                {
                    "host": IB_HOST,
                    "port": port,
                    "last_ok_at": datetime.now().isoformat(timespec="seconds"),
                },
                separators=(",", ":"),
                ensure_ascii=True,
            ),
            encoding="utf-8",
        )
    except OSError:
        pass


def _port_open(host: str, port: int, timeout: float = 1.5) -> bool:
    for fam, addr in ((socket.AF_INET, host), (socket.AF_INET6, "::1")):
        try:
            s = socket.socket(fam, socket.SOCK_STREAM)
            s.settimeout(timeout)
            s.connect((addr if fam == socket.AF_INET6 else host, port))
            s.close()
            return True
        except OSError:
            continue
    return False


def ports_to_try() -> list[int]:
    """Order: env/config port, last successful port, then common IB API ports."""
    seen: set[int] = set()
    ordered: list[int] = []
    for p in (IB_PORT, _load_persisted_port(), *_STANDARD_PORTS):
        if p is None:
            continue
        p = int(p)
        if p in seen:
            continue
        seen.add(p)
        ordered.append(p)
    return ordered


def connect_ib(
    client_id: int,
    *,
    timeout: float = 10,
    readonly: bool = True,
) -> tuple[IB, int]:
    """
    Connect to IB, trying configured and common API ports.
    Returns (connected IB instance, port used).
    """
    _ensure_event_loop()
    last_err: Exception | None = None
    tried: list[int] = []

    for port in ports_to_try():
        if not _port_open(IB_HOST, port, timeout=min(timeout, 2.0)):
            tried.append(port)
            continue
        ib = IB()
        try:
            ib.connect(
                IB_HOST,
                port,
                clientId=client_id,
                timeout=timeout,
                readonly=readonly,
            )
            _persist_port(port)
            return ib, port
        except Exception as e:
            last_err = e
            tried.append(port)
            if ib.isConnected():
                try:
                    ib.disconnect()
                except Exception:
                    pass

    hint = (
        f"Could not connect on {IB_HOST} (tried ports: {', '.join(map(str, tried)) or 'none open'}). "
        f"IB Gateway API is often 4001 (live) or 4002 (paper); TWS uses 7496/7497. "
        f"Check Gateway → Configure → Settings → API → Socket port."
    )
    if last_err:
        raise ConnectionError(f"{last_err} — {hint}") from last_err
    raise ConnectionError(hint)


def connection_hint() -> str:
    persisted = _load_persisted_port()
    parts = [f"configured={IB_PORT}"]
    if persisted and persisted != IB_PORT:
        parts.append(f"last_ok={persisted}")
    return ", ".join(parts)
