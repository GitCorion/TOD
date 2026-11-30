"""Métricas ligeras del flujo de vídeo para el panel de reproducción.

Se guardan en memoria y se consultan por clave. Nada de esto es auditable ni
persistente: es telemetría de los últimos minutos para responder una pregunta
concreta —¿por qué se cortó la película?— sin añadir una escritura SQLite por
petición Range.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Any

MAX_SAMPLES = 2000
MAX_POSITIONS = 600
STALL_SECONDS = 2.0

_SAMPLES: deque[dict[str, Any]] = deque(maxlen=MAX_SAMPLES)
_POSITIONS: dict[str, deque[tuple[float, int, bool]]] = {}
_LOCK = threading.Lock()


def record(
    *,
    key: str,
    release_id: int | None = None,
    start: int = 0,
    end: int = 0,
    bytes_sent: int = 0,
    duration_ms: float = 0.0,
    piece_wait_ms: float = 0.0,
    source: str = "",
    qbit_calls: int = 0,
    stall: bool = False,
) -> None:
    if not key:
        return
    sample = {
        "ts": time.time(),
        "key": str(key),
        "release_id": release_id,
        "start": int(start),
        "end": int(end),
        "bytes_sent": int(bytes_sent),
        "duration_ms": round(max(0.0, float(duration_ms)), 1),
        "piece_wait_ms": round(max(0.0, float(piece_wait_ms)), 1),
        "source": source,
        "qbit_calls": int(qbit_calls),
        "stall": bool(stall or piece_wait_ms > 1000),
    }
    with _LOCK:
        _SAMPLES.append(sample)


def recent(key: str, *, seconds: float = 60.0) -> list[dict[str, Any]]:
    cutoff = time.time() - max(1.0, seconds)
    with _LOCK:
        return [
            dict(sample) for sample in _SAMPLES
            if sample["key"] == str(key) and sample["ts"] >= cutoff
        ]


def record_position(session_id: str, position_ticks: int, paused: bool = False) -> None:
    if not session_id:
        return
    with _LOCK:
        samples = _POSITIONS.setdefault(
            str(session_id), deque(maxlen=MAX_POSITIONS)
        )
        samples.append((time.time(), int(position_ticks or 0), bool(paused)))


def position_stats(session_id: str, *, seconds: float = 60.0) -> dict[str, Any]:
    """Avance real de posición y número de parones en la ventana."""
    cutoff = time.time() - max(1.0, seconds)
    with _LOCK:
        samples = [
            item for item in _POSITIONS.get(str(session_id), ())
            if item[0] >= cutoff
        ]
    if len(samples) < 2:
        return {"rate": None, "stalls": 0, "samples": len(samples)}
    first_ts, first_ticks, _ = samples[0]
    last_ts, last_ticks, _ = samples[-1]
    elapsed = max(0.001, last_ts - first_ts)
    # PositionTicks van en unidades de 100 ns; se devuelve en segundos de
    # vídeo por segundo real para poder compararlo con 1.0.
    rate = max(0.0, (last_ticks - first_ticks) / 10_000_000.0 / elapsed)
    stalls = sum(
        1 for previous, current in zip(samples, samples[1:])
        if not previous[2] and current[1] <= previous[1]
        and (current[0] - previous[0]) >= STALL_SECONDS
    )
    return {
        "rate": round(rate, 3),
        "stalls": stalls,
        "samples": len(samples),
    }


def clear() -> None:
    with _LOCK:
        _SAMPLES.clear()
        _POSITIONS.clear()
