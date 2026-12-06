"""Optional reputation plugins package (Layer C)."""

from pfo.mail_guard.plugins.base import (
    RISK_ORDER,
    EvidenceLevel,
    PluginCheckResult,
    ReputationPlugin,
    RiskLevel,
    elevate_risk,
)
from pfo.mail_guard.plugins.reputation_http import (
    DEFAULT_CACHE_TTL_SECONDS,
    PLUGINS_SECRETS_FILENAME,
    STRICT_TIMEOUT_SECONDS,
    HttpReputationPlugin,
    load_plugin_api_key,
    resolve_plugins_secrets_path,
    save_plugin_api_key,
)

__all__ = [
    "DEFAULT_CACHE_TTL_SECONDS",
    "PLUGINS_SECRETS_FILENAME",
    "RISK_ORDER",
    "STRICT_TIMEOUT_SECONDS",
    "EvidenceLevel",
    "HttpReputationPlugin",
    "PluginCheckResult",
    "ReputationPlugin",
    "RiskLevel",
    "elevate_risk",
    "load_plugin_api_key",
    "resolve_plugins_secrets_path",
    "save_plugin_api_key",
]
