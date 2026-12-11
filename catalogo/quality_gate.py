"""Filtro de calidad mínima para altas automáticas y manuales.

El catálogo no debe llenarse de cortos, especiales y fichas de TMDB sin
sinopsis ni valoraciones que nunca tendrán una fuente. Este módulo decide si
un título merece entrar y explica el motivo cuando no.

Los títulos que aún no se han estrenado se dejan pasar: es normal que no
tengan valoraciones y sí tendrán fuente más adelante.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Mapping

from . import settings
from .jobs import JobError

ENABLED_KEY = "intake.quality_enabled"
MIN_RUNTIME_KEY = "intake.min_runtime_minutes"
MIN_VOTES_KEY = "intake.min_votes"
REQUIRE_OVERVIEW_KEY = "intake.require_overview"

DEFAULT_ENABLED = True
DEFAULT_MIN_RUNTIME_MINUTES = 30
DEFAULT_MIN_VOTES = 5
DEFAULT_REQUIRE_OVERVIEW = True

MIN_RUNTIME_LIMIT = 0
MAX_RUNTIME_LIMIT = 600
MAX_VOTES_LIMIT = 1_000_000

REASON_OVERVIEW = "sin_sinopsis"
REASON_VOTES = "pocas_valoraciones"
REASON_RUNTIME = "corto"

REASON_LABELS = {
    REASON_OVERVIEW: "no tiene sinopsis en TMDB",
    REASON_VOTES: "no tiene valoraciones suficientes",
    REASON_RUNTIME: "dura menos de lo permitido",
}


class QualityRejected(JobError):
    """El título no supera el filtro de calidad y no debe añadirse."""


@dataclass(frozen=True)
class Rules:
    enabled: bool = DEFAULT_ENABLED
    min_runtime_minutes: int = DEFAULT_MIN_RUNTIME_MINUTES
    min_votes: int = DEFAULT_MIN_VOTES
    require_overview: bool = DEFAULT_REQUIRE_OVERVIEW


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reasons: tuple[str, ...] = ()
    facts: dict[str, Any] = field(default_factory=dict)

    def public(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reasons": list(self.reasons),
            "message": None if self.allowed else self.facts.get("message"),
        }


def _bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on", "si", "sí")


def _int(value: Any, default: int, *, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return int(default)
    return max(low, min(high, number))


def from_values(
    *,
    enabled: Any = None,
    min_runtime_minutes: Any = None,
    min_votes: Any = None,
    require_overview: Any = None,
) -> Rules:
    return Rules(
        enabled=_bool(enabled, DEFAULT_ENABLED),
        min_runtime_minutes=_int(
            min_runtime_minutes,
            DEFAULT_MIN_RUNTIME_MINUTES,
            low=MIN_RUNTIME_LIMIT,
            high=MAX_RUNTIME_LIMIT,
        ),
        min_votes=_int(
            min_votes,
            DEFAULT_MIN_VOTES,
            low=0,
            high=MAX_VOTES_LIMIT,
        ),
        require_overview=_bool(require_overview, DEFAULT_REQUIRE_OVERVIEW),
    )


def load(db_path: str | Path) -> Rules:
    return from_values(
        enabled=settings.get_setting(db_path, ENABLED_KEY),
        min_runtime_minutes=settings.get_setting(db_path, MIN_RUNTIME_KEY),
        min_votes=settings.get_setting(db_path, MIN_VOTES_KEY),
        require_overview=settings.get_setting(db_path, REQUIRE_OVERVIEW_KEY),
    )


def save(
    db_path: str | Path,
    *,
    enabled: Any = None,
    min_runtime_minutes: Any = None,
    min_votes: Any = None,
    require_overview: Any = None,
) -> Rules:
    rules = from_values(
        enabled=enabled,
        min_runtime_minutes=min_runtime_minutes,
        min_votes=min_votes,
        require_overview=require_overview,
    )
    settings.set_setting(db_path, ENABLED_KEY, "1" if rules.enabled else "0")
    settings.set_setting(
        db_path, MIN_RUNTIME_KEY, str(rules.min_runtime_minutes)
    )
    settings.set_setting(db_path, MIN_VOTES_KEY, str(rules.min_votes))
    settings.set_setting(
        db_path, REQUIRE_OVERVIEW_KEY, "1" if rules.require_overview else "0"
    )
    return rules


def _future_date(value: Any, today: date) -> bool:
    text = str(value or "").strip()[:10]
    if not text:
        return False
    try:
        return date.fromisoformat(text) > today
    except ValueError:
        return text > today.isoformat()


def _votes(item: Mapping[str, Any]) -> int | None:
    if "vote_count" in item and item.get("vote_count") is not None:
        try:
            return int(item.get("vote_count") or 0)
        except (TypeError, ValueError):
            return None
    # Filas antiguas sin vote_count: TMDB deja vote_average a 0 cuando nadie
    # ha valorado el título.
    if item.get("vote_average") is not None:
        try:
            return 0 if float(item.get("vote_average") or 0) <= 0 else None
        except (TypeError, ValueError):
            return None
    return None


def _runtime_seconds(item: Mapping[str, Any]) -> int | None:
    value = item.get("runtime_seconds")
    if value is None:
        # TMDB devuelve `runtime` en minutos en la ficha completa.
        raw = item.get("runtime")
        if raw is None:
            return None
        try:
            minutes = int(raw)
        except (TypeError, ValueError):
            return None
        return minutes * 60 if minutes > 0 else None
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return None
    return seconds if seconds > 0 else None


def evaluate(
    item: Mapping[str, Any],
    *,
    kind: str = "movie",
    rules: Rules | None = None,
    today: date | None = None,
) -> Decision:
    """Devuelve si el título puede entrar en el catálogo.

    Solo se aplican las comprobaciones con datos conocidos: si TMDB no manda
    `runtime` (por ejemplo, en una lista) no se inventa un rechazo. Las
    fichas completas de TMDB sí traen todos los campos.
    """
    rules = rules or Rules()
    if not rules.enabled:
        return Decision(True)

    today = today or date.today()
    if _future_date(item.get("release_date") or item.get("air_date"), today):
        return Decision(True, facts={"future": True})

    reasons: list[str] = []
    facts: dict[str, Any] = {}

    if rules.require_overview and "overview" in item:
        overview = str(item.get("overview") or "").strip()
        if not overview:
            reasons.append(REASON_OVERVIEW)
            facts["overview"] = False

    votes = _votes(item)
    if votes is not None:
        facts["votes"] = votes
        if votes < rules.min_votes:
            reasons.append(REASON_VOTES)

    if kind == "movie" and rules.min_runtime_minutes > 0:
        seconds = _runtime_seconds(item)
        if seconds is not None:
            facts["runtime_seconds"] = seconds
            if seconds < rules.min_runtime_minutes * 60:
                reasons.append(REASON_RUNTIME)

    if not reasons:
        return Decision(True, facts=facts)

    facts["message"] = rejection_message(
        str(item.get("title") or item.get("name") or "Este título"),
        Decision(False, tuple(reasons), facts),
        rules,
    )
    return Decision(False, tuple(reasons), facts)


def rejection_message(
    title: str, decision: Decision, rules: Rules | None = None
) -> str:
    """Frase corta y accionable para la ficha, la importación o el log."""
    if decision.allowed:
        return ""
    rules = rules or Rules()
    reasons = decision.reasons
    parts: list[str] = []
    if REASON_OVERVIEW in reasons:
        parts.append("no tiene sinopsis en TMDB")
    if REASON_VOTES in reasons:
        votes = decision.facts.get("votes")
        if votes is None:
            parts.append(
                f"no llega a {rules.min_votes} valoraciones"
            )
        else:
            parts.append(
                f"solo tiene {votes} valoración(es) y el mínimo es "
                f"{rules.min_votes}"
            )
    if REASON_RUNTIME in reasons:
        seconds = int(decision.facts.get("runtime_seconds") or 0)
        minutes = max(1, round(seconds / 60))
        parts.append(
            f"dura {minutes} min y el mínimo es "
            f"{rules.min_runtime_minutes} min"
        )
    if not parts:
        parts.append("no cumple el mínimo de calidad")
    return f"«{title}» no supera el filtro de calidad: " + " y ".join(parts)


def short_reason(decision: Decision, rules: Rules | None = None) -> str:
    rules = rules or Rules()
    if REASON_OVERVIEW in decision.reasons:
        return "sin_sinopsis"
    if REASON_VOTES in decision.reasons:
        return "pocas_valoraciones"
    if REASON_RUNTIME in decision.reasons:
        return "corto"
    return "calidad"


def require(
    item: Mapping[str, Any],
    *,
    kind: str = "movie",
    rules: Rules | None = None,
    today: date | None = None,
) -> Decision:
    """Como `evaluate`, pero lanza `QualityRejected` si no pasa."""
    decision = evaluate(item, kind=kind, rules=rules, today=today)
    if not decision.allowed:
        raise QualityRejected(
            rejection_message(
                str(item.get("title") or item.get("name") or "Este título"),
                decision,
                rules,
            )
        )
    return decision
