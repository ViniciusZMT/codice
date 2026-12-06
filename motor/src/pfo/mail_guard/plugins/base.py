"""Open plugin interface for optional URL/domain reputation checks (Layer C, FR-025)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable

RiskLevel = Literal["BAIXO", "MEDIO", "ALTO_GOLPE"]
EvidenceLevel = Literal["COMPLETA_COM_CABECALHOS", "PARCIAL_SEM_CABECALHOS"]

RISK_ORDER: dict[RiskLevel, int] = {
    "BAIXO": 0,
    "MEDIO": 1,
    "ALTO_GOLPE": 2,
}


def elevate_risk(current: RiskLevel, candidate: RiskLevel) -> RiskLevel:
    """Strictly additive risk elevation: never downgrades a local verdict."""
    return candidate if RISK_ORDER[candidate] > RISK_ORDER[current] else current


@dataclass(frozen=True, slots=True)
class PluginCheckResult:
    """Structured result returned by an optional reputation plugin."""

    plugin_name: str
    url: str
    domain: str
    risk_level: RiskLevel = "BAIXO"
    malicious: bool = False
    reason: str | None = None
    warning: str | None = None
    from_cache: bool = False
    failed_open: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize verdict to JSON-compatible dictionary."""
        return {
            "plugin_name": self.plugin_name,
            "url": self.url,
            "domain": self.domain,
            "risk_level": self.risk_level,
            "malicious": self.malicious,
            "reason": self.reason,
            "warning": self.warning,
            "from_cache": self.from_cache,
            "failed_open": self.failed_open,
        }


@runtime_checkable
class ReputationPlugin(Protocol):
    """Protocol implemented by optional external reputation plugins (Layer C)."""

    @property
    def name(self) -> str:
        """Unique plugin identifier."""
        ...

    def check_url(self, url: str) -> PluginCheckResult:
        """Evaluate URL reputation; must fail-open on external errors."""
        ...
