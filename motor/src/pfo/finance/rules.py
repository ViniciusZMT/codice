"""Deterministic, context-scoped draft categorization (FR-034, BR-027)."""

from __future__ import annotations

import re
import sqlite3
from functools import lru_cache
from typing import Any

from pfo.core.audit import new_id, record_audit
from pfo.core.clock import now_utc_iso
from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.storage.db import bump_db_revision, transaction

_MATCH_TYPES = {"CONTAINS", "EXACT", "PREFIX", "REGEX"}
_MAX_PATTERN = 128
_MAX_REGEX_INPUT = 512
# Deliberately linear-size subset: no groups, alternations, backrefs, lookarounds
# or compound quantifiers. At most one variable repeat across the expression.
_ATOM = re.compile(
    r"\\[dDsSwW.^$\[\]\\*+?{}()|-]|\[(?:\\[dDsSwW\]\\-]|[^\]\\[])+\]|[^\\[\]()^$*+?{}|]"
)
_REPEAT = re.compile(r"[+*?]|\{([0-9]{1,2})(?:,([0-9]{0,2}))?\}")


def _text(value: str, name: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise PfoError("VALIDATION_ERROR", f"Campo '{name}' inválido (máximo {limit} caracteres).")
    return value.strip()


@lru_cache(maxsize=256)
def _compile_safe_regex(pattern: str) -> re.Pattern[str]:
    if len(pattern) > _MAX_PATTERN:
        raise PfoError("VALIDATION_ERROR", "Expressão regular excede o limite.")
    body = pattern.removeprefix("^")
    if body.endswith("$") and not body.endswith(r"\$"):
        body = body[:-1]
    index = variable = 0
    while index < len(body):
        atom = _ATOM.match(body, index)
        if atom is None:
            break
        index = atom.end()
        repeat = _REPEAT.match(body, index)
        if repeat is not None:
            index = repeat.end()
            if repeat.group(1) is None or "," in repeat.group():
                variable += 1
    if index != len(body) or not body or variable > 1:
        raise PfoError("VALIDATION_ERROR", "Expressão regular fora do subconjunto seguro.")
    try:
        return re.compile(pattern, re.IGNORECASE)
    except (re.error, FutureWarning) as exc:
        raise PfoError("VALIDATION_ERROR", "Expressão regular inválida.") from exc


def list_rules(
    conn: sqlite3.Connection, *, context_id: str, include_inactive: bool = False
) -> list[dict[str, Any]]:
    ctx = require_active_context(conn, context_id)
    return [
        dict(row)
        for row in conn.execute(
            """
            SELECT * FROM categorization_rules
            WHERE context_id = ? AND deleted_at IS NULL AND (? OR is_active = 1)
            ORDER BY priority, created_at, id
            """,
            (ctx, include_inactive),
        )
    ]


def create_rule(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    pattern: str,
    match_type: str,
    target_category: str,
    normalized_name: str | None = None,
    priority: int = 100,
) -> dict[str, Any]:
    mode = _text(match_type, "match_type", 16).upper()
    query = _text(pattern, "pattern", _MAX_PATTERN)
    category = _text(target_category, "target_category", 120)
    name = _text(normalized_name, "normalized_name", 200) if normalized_name is not None else None
    if mode not in _MATCH_TYPES or type(priority) is not int or not -(2**31) <= priority < 2**31:
        raise PfoError("VALIDATION_ERROR", "Tipo de correspondência ou prioridade inválidos.")
    if mode == "REGEX":
        _compile_safe_regex(query)
    rule_id, now = new_id("rule"), now_utc_iso()
    with transaction(conn, immediate=True):
        ctx = require_active_context(conn, context_id)
        conn.execute(
            """
            INSERT INTO categorization_rules
                (id, context_id, pattern, match_type, target_category, normalized_name,
                 priority, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (rule_id, ctx, query, mode, category, name, priority, now, now),
        )
        row = conn.execute("SELECT * FROM categorization_rules WHERE id = ?", (rule_id,)).fetchone()
        result = dict(row)
        record_audit(
            conn,
            entity_type="categorization_rules",
            entity_id=rule_id,
            action="CREATE",
            before=None,
            after={"context_id": ctx, "priority": priority, "version": 1},
        )
        bump_db_revision(conn)
    return result


def delete_rule(conn: sqlite3.Connection, *, context_id: str, rule_id: str) -> dict[str, Any]:
    now = now_utc_iso()
    with transaction(conn, immediate=True):
        ctx = require_active_context(conn, context_id)
        cur = conn.execute(
            """
            UPDATE categorization_rules SET is_active = 0, deleted_at = ?, updated_at = ?
            WHERE id = ? AND context_id = ? AND deleted_at IS NULL
            """,
            (now, now, rule_id, ctx),
        )
        if cur.rowcount != 1:
            raise PfoError("NOT_FOUND", "Regra não encontrada neste contexto.")
        record_audit(
            conn,
            entity_type="categorization_rules",
            entity_id=rule_id,
            action="SOFT_DELETE",
            before={"context_id": ctx},
            after={"context_id": ctx, "deleted_at": now},
        )
        bump_db_revision(conn)
    return {"id": rule_id, "deleted_at": now}


def _rule_matches(rule: dict[str, Any], text: str) -> bool:
    pattern = str(rule["pattern"])
    mode = rule["match_type"]
    if mode == "REGEX":
        return (
            len(text) <= _MAX_REGEX_INPUT and _compile_safe_regex(pattern).search(text) is not None
        )
    query, description = pattern.casefold(), text.casefold()
    if mode == "EXACT":
        return description == query
    if mode == "PREFIX":
        return description.startswith(query)
    return query in description


def categorize_payload(
    conn: sqlite3.Connection, *, context_id: str, payload: dict[str, Any]
) -> dict[str, Any]:
    result = dict(payload)
    raw = result.get("raw_description", result.get("description"))
    if not isinstance(raw, str):
        return result
    result["raw_description"] = raw
    # Provenance fields are generated here, never trusted from an imported draft.
    result.pop("rule_id", None)
    result.pop("rule_version", None)
    if result.get("manual_category_confirmed") is True or (
        type(result.get("manual_category_confirmed")) is int
        and result["manual_category_confirmed"] == 1
    ):
        return result
    for rule in list_rules(conn, context_id=context_id):
        if _rule_matches(rule, raw):
            result["category"] = rule["target_category"]
            if rule["normalized_name"] is not None:
                result["normalized_name"] = rule["normalized_name"]
            result["rule_id"] = rule["id"]
            result["rule_version"] = rule["version"]
            break
    return result


def simulate_rules(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    description: str,
    category: str | None = None,
    manual_category_confirmed: bool = False,
) -> dict[str, Any]:
    ctx = require_active_context(conn, context_id)
    _text(description, "description", 4096)
    result = categorize_payload(
        conn,
        context_id=ctx,
        payload={
            "description": description,
            "raw_description": description,
            "category": category,
            "manual_category_confirmed": manual_category_confirmed,
        },
    )
    return {"context_id": ctx, "matched": "rule_id" in result, **result}
