"""Shared boundaries for offline, quarantine-only wealth imports (FR-046)."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypedDict

from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.core.logging import ensure_safe_path_within
from pfo.storage.db import transaction
from pfo.storage.staging_store import create_staging_draft
from pfo.wealth.instruments import resolve_instrument_by_ticker

MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_ROWS = 50_000
_MAX_WARNINGS = 500


@dataclass
class ImportRow:
    location: str
    payload: dict[str, Any]
    identity: dict[str, Any]


class ImportResult(TypedDict):
    draft_ids: list[str]
    warnings: list[str]
    duplicates: list[dict[str, str]]
    imported_count: int


def invalid(message: str) -> PfoError:
    return PfoError("VALIDATION_ERROR", message)


def warn(warnings: list[str], message: str) -> None:
    if len(warnings) < _MAX_WARNINGS:
        warnings.append(message)
    elif len(warnings) == _MAX_WARNINGS:
        warnings.append("Limite de avisos detalhados atingido.")


def _unsafe_path() -> PfoError:
    return PfoError("SECURITY_ERROR", "Caminho do importador fora da base local ou com link.")


def _reject_links(candidate: Path) -> os.stat_result:
    for part in reversed(candidate.parents):
        info = part.lstat()
        if stat.S_ISLNK(info.st_mode) or (
            (getattr(info, "st_file_attributes", 0) or 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise _unsafe_path()
    info = candidate.lstat()
    if stat.S_ISLNK(info.st_mode) or (
        (getattr(info, "st_file_attributes", 0) or 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise _unsafe_path()
    return info


def _open_nofollow(path: Path) -> int:
    if sys.platform == "win32":
        return os.open(path, os.O_RDONLY | os.O_BINARY)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        return os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)


def _verify_open_file(fd: int, base: Path, expected: os.stat_result, max_bytes: int) -> None:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or not os.path.samestat(expected, info):
        raise _unsafe_path()
    if sys.platform == "win32":
        # Validate the actual Windows handle too, not a fresh lookup of its name.
        import ctypes
        import msvcrt

        buf = ctypes.create_unicode_buffer(32768)
        size = ctypes.windll.kernel32.GetFinalPathNameByHandleW(
            ctypes.c_void_p(msvcrt.get_osfhandle(fd)), buf, len(buf), 0
        )
        if not 0 < size < len(buf) or not buf.value.startswith("\\\\?\\"):
            raise _unsafe_path()
        if not Path(buf.value[4:]).is_relative_to(base):
            raise _unsafe_path()
    if info.st_size > max_bytes:
        raise invalid("Arquivo de importação excede o limite de tamanho.")


def read_local_input(
    conn: sqlite3.Connection, raw: str | Path, *, max_bytes: int | None = None
) -> bytes:
    """Read a bounded regular file strictly inside the directory of the live database."""
    limit = MAX_FILE_BYTES if max_bytes is None else min(max_bytes, MAX_FILE_BYTES)
    database = next(
        (str(row[2]) for row in conn.execute("PRAGMA database_list") if row[1] == "main"), ""
    )
    if not database:
        raise _unsafe_path()
    if not isinstance(raw, str | Path) or not str(raw).strip() or "\x00" in str(raw):
        raise invalid("Arquivo de importação inválido.")
    base = Path(database).parent
    name = Path(raw).expanduser()
    if ".." in name.parts or name.drive.startswith("\\\\") or base.drive.startswith("\\\\"):
        raise _unsafe_path()
    if name.anchor and not name.is_absolute():
        raise _unsafe_path()
    if os.name == "nt" and any(":" in part for part in name.parts if part != name.anchor):
        raise _unsafe_path()
    candidate = base / name
    if not candidate.is_relative_to(base):
        raise _unsafe_path()
    try:
        expected = _reject_links(candidate)
        if not stat.S_ISREG(expected.st_mode):
            raise _unsafe_path()
        ensure_safe_path_within(base, candidate)
        if expected.st_size > limit:
            raise invalid("Arquivo de importação excede o limite de tamanho.")
        # Open the checked spelling, not the resolved path: on POSIX this
        # keeps O_NOFOLLOW effective even if the path changed after validation.
        fd = _open_nofollow(candidate)
        with os.fdopen(fd, "rb") as stream:
            _verify_open_file(stream.fileno(), base, expected, limit)
            data = stream.read(limit + 1)
    except FileNotFoundError:
        raise PfoError("NOT_FOUND", "Arquivo local de importação não encontrado.") from None
    except OSError:
        raise _unsafe_path() from None
    if len(data) > limit:
        raise invalid("Arquivo de importação excede o limite de tamanho.")
    return data


def _digest(identity: dict[str, Any]) -> str:
    encoded = json.dumps(identity, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def stage_rows(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    origin: str,
    rows: list[ImportRow],
    warnings: list[str],
    risk_level: str = "BAIXO",
) -> ImportResult:
    """Only stage drafts, keeping repeats idempotent within each PF/PJ context."""
    ids: list[str] = []
    duplicates: list[dict[str, str]] = []
    occurrences: dict[str, int] = {}
    with transaction(conn, immediate=True):
        ctx = require_active_context(conn, context_id)
        existing = {
            ref: draft_id
            for ref, draft_id in conn.execute(
                """
                SELECT source_ref, id FROM staging_drafts
                WHERE context_id = ? AND target_domain = 'WEALTH' AND source_ref LIKE ?
                """,
                (ctx, "wealth-import:%"),
            )
        }
        custody = {
            broker.casefold(): custody_id
            for custody_id, broker in conn.execute(
                "SELECT id, broker_name FROM custody_accounts WHERE context_id = ? AND deleted_at IS NULL",
                (ctx,),
            )
        }
        aliases: dict[tuple[str, str], str | None] = {}
        for row in rows:
            fingerprint = _digest(row.identity)
            # Equal-looking trades can be distinct executions. Keep their multiplicity,
            # but never count the same occurrence again when reimporting the batch.
            occurrence = occurrences.get(fingerprint, 0) if origin != "COTAHIST" else 0
            occurrences[fingerprint] = occurrence + 1
            ref = f"wealth-import:{fingerprint}:{occurrence}"
            if ref in existing:
                duplicates.append(
                    {
                        "source_ref": ref,
                        "draft_id": existing[ref],
                        "location": row.location,
                    }
                )
                continue
            data = row.payload.copy()
            if origin != "COTAHIST":
                broker = data["payload"].get("broker_name")
                if broker and broker.casefold() in custody:
                    data["custody_id"] = custody[broker.casefold()]
                elif broker:
                    warn(warnings, f"{row.location}: custódia não cadastrada no contexto.")
                key = (str(data["ticker"]), str(data["trade_date"]))
                if key not in aliases:
                    try:
                        item = resolve_instrument_by_ticker(conn, key[0], on_date=key[1])
                    except PfoError as exc:
                        if exc.code != "AMBIGUOUS_TARGET":
                            raise
                        item = None
                    aliases[key] = str(item["id"]) if item is not None else None
                if aliases[key] is not None:
                    data["instrument_id"] = aliases[key]
                else:
                    warn(
                        warnings,
                        f"{row.location}: alias não resolvido; revise o instrumento antes de aprovar.",
                    )
                if "evidence_ref" not in data:
                    data["evidence_ref"] = ref
            result = create_staging_draft(
                conn,
                context_id=ctx,
                origin=origin,
                target_domain="WEALTH",
                payload=data,
                source_ref=ref,
                risk_level=risk_level,
            )
            draft_id = str(result["id"])
            existing[ref] = draft_id
            ids.append(draft_id)
    return {
        "draft_ids": ids,
        "warnings": warnings,
        "duplicates": duplicates,
        "imported_count": len(ids),
    }
