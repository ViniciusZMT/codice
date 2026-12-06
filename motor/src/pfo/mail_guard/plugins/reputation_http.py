"""Optional HTTP URL/domain reputation plugin with strict 3s timeout, 0 retries, 24h cache, and fail-open."""

from __future__ import annotations

import json
import os
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from pfo.core.errors import PfoError
from pfo.core.logging import apply_secure_permissions, resolve_pfo_home
from pfo.mail_guard.plugins.base import PluginCheckResult, RiskLevel

STRICT_TIMEOUT_SECONDS = 3.0
DEFAULT_CACHE_TTL_SECONDS = 86_400  # 24 hours
PLUGINS_SECRETS_FILENAME = "plugins_secrets.json"


@dataclass(frozen=True, slots=True)
class _CacheEntry:
    risk_level: RiskLevel
    malicious: bool
    reason: str | None
    expires_at: float


def resolve_plugins_secrets_path(
    *,
    home_dir: str | Path | None = None,
    secrets_path: str | Path | None = None,
) -> Path:
    """Resolve local-only ~/.pfo/plugins_secrets.json (never included in .pfo bundles)."""
    if secrets_path is not None:
        return Path(secrets_path).expanduser().resolve()
    return resolve_pfo_home(home_dir) / PLUGINS_SECRETS_FILENAME


def save_plugin_api_key(
    plugin_name: str,
    api_key: str,
    *,
    home_dir: str | Path | None = None,
    secrets_path: str | Path | None = None,
) -> Path:
    """Persist a plugin API key exclusively in local 0600 ~/.pfo/plugins_secrets.json."""
    if not plugin_name.strip():
        raise PfoError("VALIDATION_ERROR", "Nome do plug-in obrigatório.")
    if not api_key.strip():
        raise PfoError("VALIDATION_ERROR", "Chave API do plug-in não pode ser vazia.")

    path = resolve_plugins_secrets_path(home_dir=home_dir, secrets_path=secrets_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    apply_secure_permissions(path.parent)

    payload: dict[str, str] = {}
    if path.exists():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(existing, dict):
                payload = {str(k): str(v) for k, v in existing.items()}
        except (OSError, ValueError):
            payload = {}

    payload[plugin_name.strip()] = api_key.strip()
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    if os.name == "posix":
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)  # 0600
    return path


def load_plugin_api_key(
    plugin_name: str,
    *,
    home_dir: str | Path | None = None,
    secrets_path: str | Path | None = None,
) -> str:
    """Load a plugin API key exclusively from local 0600 ~/.pfo/plugins_secrets.json."""
    path = resolve_plugins_secrets_path(home_dir=home_dir, secrets_path=secrets_path)
    if not path.exists():
        raise PfoError(
            "SECURITY_ERROR",
            f"Arquivo de segredos de plug-ins não encontrado: '{path.name}'.",
        )

    if os.name == "posix":
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise PfoError(
                "SECURITY_ERROR",
                f"Permissões inseguras em '{path.name}' ({oct(mode)}); exigido 0600.",
            )

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PfoError(
            "SECURITY_ERROR",
            f"Falha ao ler arquivo local de segredos '{path.name}'.",
        ) from exc

    if not isinstance(raw, dict):
        raise PfoError(
            "SECURITY_ERROR",
            f"Formato inválido em '{path.name}' (esperado objeto JSON).",
        )

    entry = raw.get(plugin_name)
    api_key = entry.get("api_key") if isinstance(entry, dict) else entry

    if not isinstance(api_key, str) or not api_key.strip():
        raise PfoError(
            "SECURITY_ERROR",
            f"Chave API ausente para o plug-in '{plugin_name}' em '{path.name}'.",
        )
    return api_key.strip()


def _extract_domain(url: str) -> str:
    candidate = url.strip()
    if not candidate:
        return ""
    if "://" not in candidate:
        candidate = f"https://{candidate}"
    parsed = urlparse(candidate)
    return (parsed.hostname or "").strip().lower().rstrip(".")


def _parse_remote_verdict(
    data: dict[str, Any], plugin_name: str
) -> tuple[RiskLevel, bool, str | None]:
    raw_risk = str(data.get("risk_level", "")).strip().upper()
    raw_verdict = str(data.get("verdict", "")).strip().lower()
    malicious_flag = bool(data.get("malicious", False))
    reason_raw = data.get("reason")
    reason_text = (
        str(reason_raw).strip() if reason_raw is not None and str(reason_raw).strip() else None
    )

    if (
        malicious_flag
        or raw_risk == "ALTO_GOLPE"
        or raw_verdict in {"malicious", "phishing", "malware", "high", "alto_golpe", "dangerous"}
    ):
        return (
            "ALTO_GOLPE",
            True,
            reason_text or f"PLUGIN_{plugin_name.upper()}:MALICIOUS_URL",
        )

    if raw_risk == "MEDIO" or raw_verdict in {"suspicious", "medium", "medio", "warning"}:
        return (
            "MEDIO",
            False,
            reason_text or f"PLUGIN_{plugin_name.upper()}:SUSPICIOUS_URL",
        )

    return ("BAIXO", False, reason_text)


class HttpReputationPlugin:
    """Optional HTTP reputation plugin (Layer C).

    Guarantees:
    - Strict timeout <= 3.0s
    - 0 retries
    - 24h in-memory domain cache
    - Fail-open to deterministic local heuristics (adds explicit warning on failure/timeout)
    - Reads API key exclusively from local 0600 ~/.pfo/plugins_secrets.json
    """

    def __init__(
        self,
        *,
        name: str,
        endpoint_url: str,
        timeout_seconds: float = STRICT_TIMEOUT_SECONDS,
        cache_ttl_seconds: int = DEFAULT_CACHE_TTL_SECONDS,
        home_dir: str | Path | None = None,
        secrets_path: str | Path | None = None,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if not name.strip():
            raise PfoError("VALIDATION_ERROR", "Nome do plug-in HTTP obrigatório.")
        endpoint = endpoint_url.strip()
        try:
            parsed = urlparse(endpoint)
            secure_endpoint = parsed.scheme == "https" and bool(parsed.netloc and parsed.hostname)
        except ValueError:
            secure_endpoint = False
        if not secure_endpoint:
            raise PfoError("SECURITY_ERROR", "Plug-in externo de reputação exige endpoint HTTPS.")
        if timeout_seconds <= 0 or timeout_seconds > STRICT_TIMEOUT_SECONDS:
            raise PfoError(
                "VALIDATION_ERROR",
                f"Timeout do plug-in deve ser > 0 e <= {STRICT_TIMEOUT_SECONDS:.1f}s.",
            )
        if cache_ttl_seconds <= 0:
            raise PfoError("VALIDATION_ERROR", "TTL de cache do plug-in deve ser positivo.")

        self._name = name.strip()
        self._endpoint_url = endpoint
        self._timeout_seconds = timeout_seconds
        self._cache_ttl_seconds = cache_ttl_seconds
        self._home_dir = home_dir
        self._secrets_path = secrets_path
        self._transport = transport
        self._clock: Callable[[], float] = clock if clock is not None else time.monotonic
        self._domain_cache: dict[str, _CacheEntry] = {}

    @property
    def name(self) -> str:
        return self._name

    @property
    def timeout_seconds(self) -> float:
        return self._timeout_seconds

    @property
    def cache_ttl_seconds(self) -> int:
        return self._cache_ttl_seconds

    def clear_cache(self) -> None:
        """Clear in-memory 24h domain reputation cache."""
        self._domain_cache.clear()

    def _get_cached(self, domain: str) -> _CacheEntry | None:
        entry = self._domain_cache.get(domain)
        if entry is None:
            return None
        if self._clock() >= entry.expires_at:
            self._domain_cache.pop(domain, None)
            return None
        return entry

    def _set_cached(
        self,
        domain: str,
        *,
        risk_level: RiskLevel,
        malicious: bool,
        reason: str | None,
    ) -> None:
        self._domain_cache[domain] = _CacheEntry(
            risk_level=risk_level,
            malicious=malicious,
            reason=reason,
            expires_at=self._clock() + float(self._cache_ttl_seconds),
        )

    def _fail_open(self, url: str, domain: str, detail: str) -> PluginCheckResult:
        return PluginCheckResult(
            plugin_name=self._name,
            url=url,
            domain=domain,
            risk_level="BAIXO",
            malicious=False,
            reason=None,
            warning=f"PLUGIN_FAIL_OPEN[{self._name}]: {detail}",
            from_cache=False,
            failed_open=True,
        )

    def check_url(self, url: str) -> PluginCheckResult:
        """Query remote URL reputation with 3s strict timeout, 0 retries, 24h cache, and fail-open."""
        domain = _extract_domain(url)
        if not domain:
            return self._fail_open(url, "", "URL inválida ou sem domínio.")

        cached = self._get_cached(domain)
        if cached is not None:
            return PluginCheckResult(
                plugin_name=self._name,
                url=url,
                domain=domain,
                risk_level=cached.risk_level,
                malicious=cached.malicious,
                reason=cached.reason,
                warning=None,
                from_cache=True,
                failed_open=False,
            )

        try:
            api_key = load_plugin_api_key(
                self._name,
                home_dir=self._home_dir,
                secrets_path=self._secrets_path,
            )
        except PfoError as exc:
            return self._fail_open(url, domain, exc.message)

        timeout = httpx.Timeout(
            connect=self._timeout_seconds,
            read=self._timeout_seconds,
            write=self._timeout_seconds,
            pool=self._timeout_seconds,
        )
        transport = (
            self._transport if self._transport is not None else httpx.HTTPTransport(retries=0)
        )

        try:
            with httpx.Client(
                timeout=timeout,
                transport=transport,
                follow_redirects=False,
            ) as client:
                response = client.post(
                    self._endpoint_url,
                    json={"url": url, "domain": domain},
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Accept": "application/json",
                        "User-Agent": "pfo-mail-guard/1.0",
                    },
                )
        except httpx.TimeoutException:
            return self._fail_open(
                url,
                domain,
                f"timeout após {self._timeout_seconds:.1f}s (fail-open para heurísticas locais).",
            )
        except (httpx.HTTPError, OSError) as exc:
            return self._fail_open(
                url,
                domain,
                f"erro de rede/transporte ({type(exc).__name__}); fail-open para camada local.",
            )

        if response.status_code != 200:
            return self._fail_open(
                url,
                domain,
                f"HTTP {response.status_code} recebido do provedor externo (fail-open).",
            )

        try:
            payload = response.json()
        except ValueError:
            return self._fail_open(url, domain, "resposta JSON inválida do provedor externo.")

        if not isinstance(payload, dict):
            return self._fail_open(url, domain, "payload JSON inesperado (esperado objeto).")

        risk_level, malicious, reason = _parse_remote_verdict(payload, self._name)
        self._set_cached(domain, risk_level=risk_level, malicious=malicious, reason=reason)
        return PluginCheckResult(
            plugin_name=self._name,
            url=url,
            domain=domain,
            risk_level=risk_level,
            malicious=malicious,
            reason=reason,
            warning=None,
            from_cache=False,
            failed_open=False,
        )
