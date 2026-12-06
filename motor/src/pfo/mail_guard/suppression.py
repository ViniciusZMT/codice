"""FR-068: inert mailing-list header signals and profile-local suppression."""

from __future__ import annotations

import hashlib
import hmac
import io
import re
import sqlite3
from dataclasses import dataclass, field
from email import policy
from email.parser import BytesHeaderParser
from pathlib import Path
from typing import BinaryIO, Literal, TypedDict
from urllib.parse import urlsplit

from pfo.core.audit import new_id
from pfo.core.clock import now_utc_iso
from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.mail_guard.blob_store import CHUNK_BYTES, open_blob_stream, record_mail_audit
from pfo.storage.db import transaction

SuppressionMatch = Literal["SENDER_EXACT", "DOMAIN", "LIST_ID"]
_MATCH_TYPES = ("SENDER_EXACT", "DOMAIN", "LIST_ID")
_HEADER_LIMIT = 64 * 1024
_LIST_HEADER = re.compile(r"[^<>]*<([^<>]+)>")
_URL_ITEM = re.compile(r"<([^<>\s]+)>")
_ASCII_ATOM = r"[a-z0-9!#$%&'*+/=?^_\x60{|}~-]+"
_DOT_ATOM = re.compile(rf"{_ASCII_ATOM}(?:\.{_ASCII_ATOM})*")
_DNS_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_DOMAIN = re.compile(rf"{_DNS_LABEL}(?:\.{_DNS_LABEL})+")
_FOLD = re.compile(r"\r?\n[ \t]+")


class UnsubscribeInspection(TypedDict):
    has_list_unsub: bool
    has_rfc8058_one_click: bool
    unsub_dkim_aligned: bool
    list_id: str | None
    mechanisms: list[str]
    outbound_http_performed: Literal[False]


class SuppressionRule(TypedDict):
    rule_id: str
    profile_id: str
    match_type: SuppressionMatch
    match_value: str
    reason: str | None
    created_at: str


class SuppressionCreation(TypedDict):
    rule_id: str
    created: bool
    suppressed_message_count: int
    uninspected_message_count: int
    outbound_http_performed: Literal[False]


class SuppressionApplication(TypedDict):
    suppressed_locally: bool
    changed: bool
    inspection_incomplete: bool
    outbound_http_performed: Literal[False]


class SuppressionDeletion(TypedDict):
    rule_id: str
    deleted: bool
    unsuppressed_message_count: int
    uninspected_message_count: int
    outbound_http_performed: Literal[False]


def _domain(value: str) -> str | None:
    if len(value) > 253 or not value.isascii():
        return None
    candidate = value.lower()
    return candidate if _DOMAIN.fullmatch(candidate) else None


def _sender(value: str) -> str | None:
    if len(value) > 254 or not value.isascii():
        return None
    local, _, domain = value.lower().partition("@")
    if len(local) > 64 or not _DOT_ATOM.fullmatch(local) or not _domain(domain):
        return None
    return f"{local}@{domain}"


def _list_id(value: str) -> str | None:
    if len(value) > 255 or not value.isascii():
        return None
    candidate = value.lower()
    return candidate if "." in candidate and _DOT_ATOM.fullmatch(candidate) else None


def _bounded_headers(stream: BinaryIO) -> dict[str, list[str]]:
    block = bytearray()
    while (line := stream.readline(_HEADER_LIMIT - len(block) + 1)) not in (b"", b"\n", b"\r\n"):
        block.extend(line)
        if len(block) > _HEADER_LIMIT:
            raise PfoError("VALIDATION_ERROR", "Cabeçalho MIME acima do limite local.")
    headers = BytesHeaderParser(policy=policy.compat32).parsebytes(bytes(block))
    selected: dict[str, list[str]] = {}
    for name, value in headers.raw_items():
        key = name.lower()
        if key in ("list-id", "list-unsubscribe", "list-unsubscribe-post"):
            selected.setdefault(key, []).append(_FOLD.sub(" ", value).strip(" \t"))
    return selected


def _uri_scheme(value: str) -> str | None:
    # Structural recognition only. Do not decode, retain, resolve or dispatch an endpoint.
    if not re.fullmatch(r"[\x21-\x7e]+", value) or "\\" in value:
        return None
    try:
        uri = urlsplit(value)
        if uri.scheme in ("http", "https"):
            if uri.hostname and uri.username is None and uri.password is None:
                _ = uri.port  # Reject malformed ports.
                return uri.scheme
        elif uri.scheme == "mailto" and not uri.netloc and uri.path:
            return "mailto"
        elif uri.scheme != "mailto" and uri.scheme and (uri.netloc or uri.path):
            # RFC 8058 permits additional non-HTTP/S URIs. Keep them opaque.
            return "other"
    except ValueError:
        pass
    return None


def _interpret(headers: dict[str, list[str]], *, unsub_dkim_aligned: bool) -> UnsubscribeInspection:
    unsub = headers.get("list-unsubscribe", [])
    posts = headers.get("list-unsubscribe-post", [])
    list_ids = headers.get("list-id", [])
    identifier: str | None = None
    if len(list_ids) == 1 and (match := _LIST_HEADER.fullmatch(list_ids[0])) is not None:
        identifier = _list_id(match[1].replace(" ", "").replace("\t", ""))
    schemes: list[str] = []
    # Extract a comma-separated sequence of bracketed URLs without treating a
    # comma inside a URI as a separator. Malformed syntax is only header presence.
    valid_list = len(unsub) == 1 and bool(unsub[0])
    valid_uris = True
    if valid_list:
        tail = unsub[0]
        while tail:
            item = _URL_ITEM.match(tail)
            if item is None:
                valid_list = False
                break
            if (scheme := _uri_scheme(item[1])) is not None:
                schemes.append(scheme)
            else:
                valid_uris = False
            tail = tail[item.end() :].lstrip(" \t")
            if tail:
                if not tail.startswith(",") or not tail[1:].strip(" \t"):
                    valid_list = False
                    break
                tail = tail[1:].lstrip(" \t")
    return {
        "has_list_unsub": bool(unsub),
        "has_rfc8058_one_click": (
            valid_list
            and valid_uris
            and posts == ["List-Unsubscribe=One-Click"]
            and schemes.count("https") == 1
            and "http" not in schemes
        ),
        "unsub_dkim_aligned": bool(valid_list and len(posts) <= 1 and unsub_dkim_aligned),
        "list_id": identifier,
        "mechanisms": [name for name in dict.fromkeys(schemes) if name != "other"]
        if valid_list
        else [],
        "outbound_http_performed": False,
    }


def inspect_list_unsubscribe(
    raw_mime: bytes, *, unsub_dkim_aligned: bool = False
) -> UnsubscribeInspection:
    """Inspect syntax only; DKIM evidence must come separately from the trusted verifier."""
    if not isinstance(raw_mime, bytes) or type(unsub_dkim_aligned) is not bool:
        raise PfoError(
            "VALIDATION_ERROR", "A inspeção exige MIME binário e um sinal DKIM booleano."
        )
    return _interpret(_bounded_headers(io.BytesIO(raw_mime)), unsub_dkim_aligned=unsub_dkim_aligned)


def _profile(conn: sqlite3.Connection, profile_id: str) -> None:
    if profile_id not in ("PF", "PJ"):
        raise PfoError("VALIDATION_ERROR", "profile_id deve ser PF ou PJ.")
    require_active_context(conn, profile_id)


def _id(value: str) -> str:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 200
        or not value.isprintable()
        or not value.strip()
    ):
        raise PfoError("VALIDATION_ERROR", "Identificador local inválido.")
    return value


def _message(conn: sqlite3.Connection, profile_id: str, message_pk: str) -> sqlite3.Row:
    row: sqlite3.Row | None = conn.execute(
        """SELECT message_pk, sender_address, raw_sha256, blob_rel_path, unsub_dkim_aligned,
                  suppressed_locally, has_list_unsub FROM mail_messages WHERE profile_id=? AND message_pk=?""",
        (profile_id, _id(message_pk)),
    ).fetchone()
    if row is None:
        raise PfoError(
            "SECURITY_ERROR",
            "Mensagem indisponível no perfil autorizado.",
            details={"code": "DLP_PROFILE_BOUNDARY"},
        )
    return row


def _blob_inspection(
    base_dir: str | Path, profile_id: str, row: sqlite3.Row, *, aligned: bool = False
) -> UnsubscribeInspection:
    with open_blob_stream(
        base_dir, profile_id=profile_id, blob_rel_path=row["blob_rel_path"]
    ) as stream:
        if aligned:
            # Authenticate the snapshot before associating stored DKIM evidence with these bytes.
            digest = hashlib.sha256()
            while chunk := stream.read(CHUNK_BYTES):
                digest.update(chunk)
            if not hmac.compare_digest(digest.hexdigest(), row["raw_sha256"]):
                raise PfoError(
                    "INTEGRITY_ERROR", "O blob MIME não corresponde ao hash de ingestão."
                )
            stream.seek(0)
        return _interpret(_bounded_headers(stream), unsub_dkim_aligned=aligned)


def inspect_message_unsubscribe(
    conn: sqlite3.Connection,
    base_dir: str | Path,
    *,
    profile_id: str,
    message_pk: str,
    unsub_dkim_aligned: bool | None = None,
) -> UnsubscribeInspection:
    """Inspect inert headers and keep only flags. Explicit DKIM evidence is a trusted input."""
    _profile(conn, profile_id)
    if unsub_dkim_aligned is not None and type(unsub_dkim_aligned) is not bool:
        raise PfoError("VALIDATION_ERROR", "O sinal DKIM deve ser booleano.")
    row = _message(conn, profile_id, message_pk)
    stored = bool(row["unsub_dkim_aligned"])
    result = _blob_inspection(
        base_dir,
        profile_id,
        row,
        aligned=stored if unsub_dkim_aligned is None else unsub_dkim_aligned,
    )
    with transaction(conn, immediate=True):
        _profile(conn, profile_id)
        current = _message(conn, profile_id, message_pk)
        if any(current[k] != row[k] for k in ("raw_sha256", "blob_rel_path")) or (
            unsub_dkim_aligned is None and bool(current["unsub_dkim_aligned"]) != stored
        ):
            raise PfoError(
                "INTEGRITY_ERROR", "A referência MIME ou o sinal DKIM mudou durante a leitura."
            )
        aligned = stored if unsub_dkim_aligned is None else result["unsub_dkim_aligned"]
        if (
            bool(current["has_list_unsub"]) != result["has_list_unsub"]
            or bool(current["unsub_dkim_aligned"]) != aligned
        ):
            conn.execute(
                """UPDATE mail_messages SET has_list_unsub=?, unsub_dkim_aligned=?
                WHERE profile_id=? AND message_pk=?""",
                (result["has_list_unsub"], aligned, profile_id, message_pk),
            )
    return result


def _policy_value(match_type: SuppressionMatch, value: str) -> str:
    if isinstance(value, str):
        if match_type == "LIST_ID":
            result = _list_id(
                value[1:-1] if value.startswith("<") and value.endswith(">") else value
            )
        elif match_type == "DOMAIN":
            result = _domain(value)
        else:
            result = _sender(value)
        if result is not None:
            return result
    raise PfoError("VALIDATION_ERROR", "Identificador de supressão inválido.")


def _human(actor: str) -> None:
    if actor != "human":
        raise PfoError(
            "SECURITY_ERROR", "Apenas o titular pode alterar regras locais de supressão."
        )


def _blob_base(conn: sqlite3.Connection, base_dir: str | Path | None) -> str | Path | None:
    if base_dir is not None:
        return base_dir
    for _, label, filename in conn.execute("PRAGMA database_list"):
        if label == "main" and filename:
            return Path(filename).parent
    return None


@dataclass(slots=True)
class _Targets:
    senders: set[str] = field(default_factory=set)
    domains: set[str] = field(default_factory=set)
    lists: set[str] = field(default_factory=set)

    def add(self, kind: SuppressionMatch, value: str) -> None:
        if kind == "SENDER_EXACT":
            self.senders.add(value)
        elif kind == "DOMAIN":
            self.domains.add(value)
        else:
            self.lists.add(value)

    def matches(
        self,
        row: sqlite3.Row,
        *,
        profile_id: str,
        base_dir: str | Path | None,
        list_id: str | None = None,
    ) -> bool | None:
        sender = _sender(row["sender_address"])
        if sender is not None:
            domain = sender.split("@", 1)[1]
            if sender in self.senders or any(
                domain == root or domain.endswith("." + root) for root in self.domains
            ):
                return True
        if not self.lists:
            return False
        if list_id is not None:
            return list_id in self.lists
        if base_dir is None:
            return None
        try:
            return _blob_inspection(base_dir, profile_id, row)["list_id"] in self.lists
        except PfoError as exc:
            if exc.code == "NOT_FOUND":
                # A portable DB can intentionally be restored without its MIME blobs.
                return None
            raise


def list_suppression_rules(conn: sqlite3.Connection, *, profile_id: str) -> list[SuppressionRule]:
    _profile(conn, profile_id)
    return [
        {
            "rule_id": row["rule_id"],
            "profile_id": profile_id,
            "match_type": row["match_type"],
            "match_value": row["match_value"],
            "reason": row["reason"],
            "created_at": row["created_at"],
        }
        for row in conn.execute(
            """SELECT rule_id, match_type, match_value, reason, created_at
            FROM mail_suppression_rules WHERE profile_id=? ORDER BY rowid""",
            (profile_id,),
        )
    ]


def _targets(conn: sqlite3.Connection, profile_id: str) -> _Targets:
    result = _Targets()
    for rule in list_suppression_rules(conn, profile_id=profile_id):
        result.add(rule["match_type"], rule["match_value"])
    return result


def _set_flag(conn: sqlite3.Connection, profile_id: str, message_pk: str, state: bool) -> bool:
    result = conn.execute(
        """UPDATE mail_messages SET suppressed_locally=? WHERE profile_id=? AND message_pk=?
        AND suppressed_locally<>?""",
        (state, profile_id, message_pk, state),
    )
    if result.rowcount:
        record_mail_audit(
            conn,
            profile_id=profile_id,
            entity_type="mail_message",
            entity_id=message_pk,
            action="MESSAGE_SUPPRESSED_LOCALLY" if state else "MESSAGE_UNSUPPRESSED_LOCALLY",
            actor="system",
            details={"outbound_http_performed": False},
        )
    return bool(result.rowcount)


def _rows(conn: sqlite3.Connection, profile_id: str, *, suppressed: bool) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT message_pk, sender_address, blob_rel_path FROM mail_messages
        WHERE profile_id=? AND suppressed_locally=? ORDER BY rowid""",
        (profile_id, suppressed),
    ).fetchall()


def create_suppression_rule(
    conn: sqlite3.Connection,
    *,
    profile_id: str,
    match_type: SuppressionMatch,
    match_value: str,
    reason: str | None = None,
    actor: str = "human",
    base_dir: str | Path | None = None,
    origin: Literal["local_cli", "mcp"] = "local_cli",
) -> SuppressionCreation:
    """Create a local rule. Actor/channel are assigned by the trusted adapter."""
    if (origin, actor) not in (("local_cli", "human"), ("mcp", "agent")):
        raise PfoError("SECURITY_ERROR", "Canal não autorizado a criar regra de supressão.")
    if match_type not in _MATCH_TYPES:
        raise PfoError("VALIDATION_ERROR", "Tipo de regra de supressão inválido.")
    if reason is not None and (
        not isinstance(reason, str) or len(reason) > 500 or not reason.isprintable()
    ):
        raise PfoError("VALIDATION_ERROR", "Justificativa de supressão inválida.")
    value = _policy_value(match_type, match_value)
    targets = _Targets()
    targets.add(match_type, value)
    with transaction(conn, immediate=True):
        _profile(conn, profile_id)
        prior = conn.execute(
            """SELECT rule_id FROM mail_suppression_rules
            WHERE profile_id=? AND match_type=? AND match_value=?""",
            (profile_id, match_type, value),
        ).fetchone()
        rule_id = new_id("msup") if prior is None else str(prior[0])
        if prior is None:
            conn.execute(
                """INSERT INTO mail_suppression_rules (rule_id, profile_id, match_type,
                    match_value, reason, created_at) VALUES (?, ?, ?, ?, ?, ?)""",
                (rule_id, profile_id, match_type, value, reason, now_utc_iso()),
            )
        changed = incomplete = 0
        root = _blob_base(conn, base_dir) if targets.lists else None
        for row in _rows(conn, profile_id, suppressed=False):
            match = targets.matches(row, profile_id=profile_id, base_dir=root)
            if match:
                changed += _set_flag(conn, profile_id, row["message_pk"], True)
            elif match is None:
                incomplete += 1
        if prior is None:
            record_mail_audit(
                conn,
                profile_id=profile_id,
                entity_type="mail_suppression_rule",
                entity_id=rule_id,
                action="SUPPRESSION_RULE_CREATED",
                actor=actor,
                details={
                    "channel": origin,
                    "match_type": match_type,
                    "suppressed_message_count": changed,
                    "uninspected_message_count": incomplete,
                    "outbound_http_performed": False,
                },
            )
    return {
        "rule_id": rule_id,
        "created": prior is None,
        "suppressed_message_count": changed,
        "uninspected_message_count": incomplete,
        "outbound_http_performed": False,
    }


def apply_suppression_to_message(
    conn: sqlite3.Connection,
    *,
    profile_id: str,
    message_pk: str,
    list_id: str | None = None,
    base_dir: str | Path | None = None,
) -> SuppressionApplication:
    """Apply the current rules to one message; missing blob evidence leaves its flag unchanged."""
    identifier = None if list_id is None else _policy_value("LIST_ID", list_id)
    with transaction(conn, immediate=True):
        _profile(conn, profile_id)
        row = _message(conn, profile_id, message_pk)
        targets = _targets(conn, profile_id)
        root = _blob_base(conn, base_dir) if targets.lists and identifier is None else None
        match = targets.matches(row, profile_id=profile_id, base_dir=root, list_id=identifier)
        state = bool(row["suppressed_locally"]) if match is None else match
        changed = _set_flag(conn, profile_id, message_pk, state)
    return {
        "suppressed_locally": state,
        "changed": changed,
        "inspection_incomplete": match is None,
        "outbound_http_performed": False,
    }


def delete_suppression_rule(
    conn: sqlite3.Connection,
    *,
    profile_id: str,
    rule_id: str,
    actor: str = "human",
    base_dir: str | Path | None = None,
) -> SuppressionDeletion:
    """Delete a local rule and re-evaluate only flags that might need to be cleared."""
    _human(actor)
    with transaction(conn, immediate=True):
        _profile(conn, profile_id)
        deleted = conn.execute(
            "DELETE FROM mail_suppression_rules WHERE profile_id=? AND rule_id=?",
            (profile_id, _id(rule_id)),
        )
        if deleted.rowcount != 1:
            raise PfoError(
                "SECURITY_ERROR",
                "Regra indisponível no perfil autorizado.",
                details={"code": "DLP_PROFILE_BOUNDARY"},
            )
        targets = _targets(conn, profile_id)
        root = _blob_base(conn, base_dir) if targets.lists else None
        changed = incomplete = 0
        for row in _rows(conn, profile_id, suppressed=True):
            match = targets.matches(row, profile_id=profile_id, base_dir=root)
            if match is False:
                changed += _set_flag(conn, profile_id, row["message_pk"], False)
            elif match is None:
                incomplete += 1
        record_mail_audit(
            conn,
            profile_id=profile_id,
            entity_type="mail_suppression_rule",
            entity_id=rule_id,
            action="SUPPRESSION_RULE_DELETED",
            actor="human",
            details={
                "unsuppressed_message_count": changed,
                "uninspected_message_count": incomplete,
                "outbound_http_performed": False,
            },
        )
    return {
        "rule_id": rule_id,
        "deleted": True,
        "unsuppressed_message_count": changed,
        "uninspected_message_count": incomplete,
        "outbound_http_performed": False,
    }
