"""Local DKIM/DMARC verification over original MIME bytes (FR-060).

DNS is an injected dependency. No transport headers can substitute for a
cryptographic result, and this module never dispatches an unsubscribe request.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import io
import re
import sqlite3
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from email import policy
from email.parser import HeaderParser
from pathlib import Path
from time import time_ns
from typing import BinaryIO, Literal, Protocol, TypedDict, runtime_checkable
from urllib.parse import urlsplit

import idna
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa

from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.mail_guard.blob_store import CHUNK_BYTES, open_blob_stream, record_mail_audit
from pfo.storage.db import transaction

DomainAuth = Literal[
    "VERIFIED_PASS", "CLAIM_UNVERIFIED", "SOFT_FAIL", "HARD_FAIL", "IDN_CONFUSABLE"
]
Policy = Literal["none", "quarantine", "reject"]
_HEADERS_MAX = 128 * 1024
_MAX_SIGNATURES = 8
_MAX_DNS_QUERIES = 80  # Up to nine eight-query walks plus eight selectors.
_NAME = re.compile(rb"[!-9;-~]+")
_TAG = re.compile(rb"[A-Za-z][A-Za-z0-9_]*")
_WSP = re.compile(rb"[ \t]+")
_FOLD = re.compile(rb"\r\n(?=[ \t])")
_BASE64_WS = re.compile(rb"[ \t\r\n]+")
_SELECTOR = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.I | re.ASCII)
_SAFE_SKELETON = re.compile(r"[a-z0-9-]+")
_UNSUB_FIELDS = frozenset({b"list-unsubscribe", b"list-unsubscribe-post"})
_METHOD_RESULT = re.compile(
    r"^\s*(dkim|dmarc|spf)(?:/\d+)?\s*=\s*"
    r"(pass|fail|softfail|neutral|none|policy|temperror|permerror)(?=\s|$)",
    re.I | re.ASCII,
)

# A deliberately conservative subset of UTS #39's skeleton mappings for
# look-alike Latin, Greek and Cyrillic characters. Not a whole-Unicode table.
_CONFUSABLES = str.maketrans(
    {
        "\u0430": "a",
        "\u0441": "c",
        "\u0435": "e",
        "\u04bb": "h",
        "\u0456": "i",
        "\u0458": "j",
        "\u043a": "k",
        "\u043c": "m",
        "\u043e": "o",
        "\u0440": "p",
        "\u0455": "s",
        "\u0442": "t",
        "\u0445": "x",
        "\u0443": "y",
        "\u0475": "v",
        "\u0501": "d",
        "\u051b": "q",
        "\u051d": "w",
        "\u04cf": "l",
        "\u03b1": "a",
        "\u03b2": "b",
        "\u03b5": "e",
        "\u03b9": "i",
        "\u03ba": "k",
        "\u03bd": "v",
        "\u03bf": "o",
        "\u03c1": "p",
        "\u03c4": "t",
        "\u03c5": "u",
        "\u03c7": "x",
        "\u03f2": "c",
    }
)
_POLICY_VALUES: dict[bytes, Policy] = {
    b"none": "none",
    b"quarantine": "quarantine",
    b"reject": "reject",
}


class DnsTxtResolver(Protocol):
    """Return one joined TXT string per RR; raise OSError for transient failures."""

    def resolve_txt(self, domain: str) -> Sequence[str]: ...


@runtime_checkable
class _DnsExistence(Protocol):
    def domain_exists(self, domain: str) -> bool | None: ...


class DeliveryClaim(TypedDict):
    authserv_id: str | None
    trusted_boundary: bool
    methods: dict[str, str]


class DkimEvidence(TypedDict):
    signing_domain: str | None
    algorithm: str | None
    status: str
    aligned: bool
    partial_body_length_rejected: bool
    body_length_tag: int | None
    covered_unsubscribe_fields: list[str]


class DmarcEvidence(TypedDict):
    tree_walk_queries: list[str]
    policy_domain: str | None
    organizational_domain: str | None
    effective_policy: Policy | None
    adkim: Literal["r", "s"] | None
    aligned_dkim: bool
    dns_indeterminate: bool


class CryptographicEvidence(TypedDict):
    dkim: list[DkimEvidence]
    dmarc: DmarcEvidence


class HeuristicEvidence(TypedDict):
    author_domain: str | None
    author_idn_findings: list[str]
    signing_domains_flagged: int
    malformed_or_missing_from: bool


class AuthVerification(TypedDict):
    domain_auth: DomainAuth
    observed_at_delivery: list[DeliveryClaim]
    cryptographically_verified: CryptographicEvidence
    heuristic: HeuristicEvidence
    unsub_dkim_aligned: bool


@dataclass(frozen=True, slots=True)
class _Domain:
    ascii: str | None
    findings: tuple[str, ...] = ()


def _domain(raw: str) -> _Domain:
    name = raw.removesuffix(".")
    if not name or len(name) > 253:
        return _Domain(None)
    findings: set[str] = set()
    for label in name.split("."):
        try:
            # Decode raw punycode first so prohibited characters remain visible
            # even when IDNA validation subsequently rejects the A-label.
            decoded = (
                label[4:].encode("ascii").decode("punycode")
                if label.lower().startswith("xn--")
                else label
            )
        except UnicodeError:
            return _Domain(None)
        if any(
            unicodedata.category(c) in {"Cf", "Cc", "Cs"}
            or c.isspace()
            or ord(c) in range(0xFE00, 0xFE10)
            or ord(c) in range(0xE0100, 0xE01F0)
            or c in "\u034f\u115f\u1160\u17b4\u17b5\u3164\uffa0"
            for c in decoded
        ):
            findings.add("INVISIBLE_OR_BIDI_CONTROL")
        normalized = unicodedata.normalize("NFD", decoded).lower()
        scripts = {
            prefix
            for c in normalized
            if c.isalpha()
            for prefix in ("LATIN", "CYRILLIC", "GREEK")
            if unicodedata.name(c, "").startswith(prefix)
        }
        if len(scripts) > 1:
            findings.add("MIXED_SCRIPT")
        if scripts & {"CYRILLIC", "GREEK"}:
            # NFD and a confusables mapping per UTS #39. The heuristic reports
            # labels with a whole ASCII look-alike, not a brand attribution.
            skeleton = unicodedata.normalize("NFD", normalized.translate(_CONFUSABLES))
            if _SAFE_SKELETON.fullmatch(skeleton):
                findings.add("CONFUSABLE_SKELETON")
    try:
        ascii_name = idna.encode(unicodedata.normalize("NFC", name.lower())).decode("ascii")
    except (idna.IDNAError, UnicodeError):
        ascii_name = None
    return _Domain(ascii_name, tuple(sorted(findings)))


@dataclass(frozen=True, slots=True)
class _Header:
    name: bytes
    raw: bytes

    @property
    def value(self) -> bytes:
        return self.raw.partition(b":")[2]


def _read_headers(stream: BinaryIO) -> list[_Header]:
    fields: list[bytearray] = []
    remaining = _HEADERS_MAX
    while True:
        line = stream.readline(remaining + 1)
        remaining -= len(line)
        if remaining < 0 or len(fields) > 1024:
            raise PfoError("VALIDATION_ERROR", "Cabeçalhos de autenticação excedem o limite.")
        if line in (b"\n", b"\r\n", b""):
            break
        data = line.removesuffix(b"\n").removesuffix(b"\r") if line.endswith(b"\n") else line
        if b"\r" in data or b"\x00" in data:
            raise PfoError("VALIDATION_ERROR", "Cabeçalho MIME inválido para autenticação.")
        if data.startswith((b" ", b"\t")):
            if not fields:
                raise PfoError("VALIDATION_ERROR", "Continuação de cabeçalho MIME inválida.")
            fields[-1].extend(b"\r\n" + data)
        else:
            name, colon, _ = data.partition(b":")
            if not colon or not _NAME.fullmatch(name.rstrip(b" \t")):
                raise PfoError("VALIDATION_ERROR", "Campo de cabeçalho MIME inválido.")
            fields.append(bytearray(data))
    return [
        _Header(bytes(raw.split(b":", 1)[0]).rstrip(b" \t").lower(), bytes(raw)) for raw in fields
    ]


def _author_domain(headers: list[_Header]) -> _Domain:
    authors = [header for header in headers if header.name == b"from"]
    if len(authors) != 1:
        return _Domain(None)
    try:
        value = _FOLD.sub(b"", authors[0].value).decode("utf-8")
        parser = HeaderParser(policy=policy.SMTPUTF8)
        addr = parser.parsestr("From:" + value + "\r\n\r\n")["From"]
        addresses = addr.addresses
        if len(addresses) != 1 or not addresses[0].username:
            return _Domain(None)
        # Retain IDN findings even if the domain itself is not valid IDNA.
        domain = _domain(str(addresses[0].domain))
        return _Domain(None, domain.findings) if addr.defects else domain
    except (ValueError, IndexError, RecursionError, AttributeError):
        return _Domain(None)


def _tag_list(raw: bytes) -> dict[bytes, bytes]:
    tags: dict[bytes, bytes] = {}
    parts = raw.strip().removesuffix(b";").split(b";")
    for part in parts:
        name, equals, value = part.partition(b"=")
        name = name.strip(b" \t\r\n")
        if not equals or not _TAG.fullmatch(name) or name in tags:
            raise ValueError("tag list")
        tags[name] = value.strip(b" \t\r\n")
    return tags


def _auth_results_parts(value: str) -> list[str]:
    """Split RFC 8601 clauses, ignoring semicolons in comments/quoted strings."""
    parts: list[str] = []
    start = depth = 0
    quoted = escaped = False
    for i, char in enumerate(value):
        if escaped:
            escaped = False
        elif char == "\\" and (depth or quoted):
            escaped = True
        elif char == '"' and not depth:
            quoted = not quoted
        elif char == "(" and not quoted:
            depth += 1
        elif char == ")" and not quoted:
            depth -= 1
            if depth < 0:
                return []
        elif char == ";" and not (depth or quoted):
            parts.append(value[start:i].strip())
            start = i + 1
    if depth or quoted or escaped:
        return []
    return [*parts, value[start:].strip()]


def _claims(
    headers: list[_Header], trusted_authserv_ids: Sequence[str], *, offline: bool
) -> list[DeliveryClaim]:
    trusted = {name.lower() for name in trusted_authserv_ids} if not offline else set()
    observed: list[DeliveryClaim] = []
    for header in headers:
        if header.name != b"authentication-results":
            continue
        value = _FOLD.sub(b"", header.value).decode("ascii", errors="replace")
        parts = _auth_results_parts(value) if len(value) <= 4096 else []
        authserv_id = None
        methods: dict[str, str] = {}
        if parts:
            first = parts[0].split()
            if first and (len(first) == 1 or (len(first) == 2 and first[1].isdigit())):
                authserv = _domain(first[0])
                if not authserv.findings:
                    authserv_id = authserv.ascii
            for part in parts[1:]:
                if match := _METHOD_RESULT.match(part):
                    method, status = match.groups()
                    methods.setdefault(method.lower(), status.lower())
        observed.append(
            {
                "authserv_id": authserv_id,
                "trusted_boundary": authserv_id in trusted,
                "methods": methods,
            }
        )
        if len(observed) == 8:
            break
    return observed


@dataclass(frozen=True, slots=True)
class _DmarcRecord:
    domain: str
    p: Policy
    sp: Policy | None
    np: Policy | None
    adkim: Literal["r", "s"]
    psd: bytes
    test_mode: bool


@dataclass(frozen=True, slots=True)
class _Walk:
    organizational_domain: str
    policy: _DmarcRecord | None
    indeterminate: bool


def _known_rua(raw: bytes) -> bool:
    for address in raw.split(b","):
        try:
            uri = urlsplit(address.strip().decode("ascii"))
        except (ValueError, UnicodeError):
            continue
        if (uri.scheme == "mailto" and "@" in uri.path) or (
            uri.scheme in ("https", "http") and uri.hostname
        ):
            return True
    return False


def _dmarc_record(domain: str, answers: Sequence[str]) -> _DmarcRecord | None:
    candidates = [
        answer for answer in answers if re.match(r"^\s*v\s*=\s*DMARC1\s*(?:;|$)", answer, re.ASCII)
    ]
    if len(candidates) != 1:
        return None
    try:
        tags = _tag_list(candidates[0].encode("ascii"))
    except ValueError:
        return None
    policies = [_POLICY_VALUES.get(tags.get(key, b"")) for key in (b"p", b"sp", b"np")]
    p, sp, np = policies
    if p is None or (b"sp" in tags and sp is None) or (b"np" in tags and np is None):
        if not _known_rua(tags.get(b"rua", b"")):
            return None
        p, sp, np = "none", None, None
    return _DmarcRecord(
        domain,
        p,
        sp,
        np,
        "s" if tags.get(b"adkim") == b"s" else "r",
        tags.get(b"psd", b"u"),
        tags.get(b"t") == b"y",
    )


class _Dns:
    def __init__(self, resolver: DnsTxtResolver | None) -> None:
        self._resolver = resolver
        self._cache: dict[str, tuple[str, ...]] = {}
        self.walk_queries: list[str] = []
        self.failed_queries: set[str] = set()
        self.indeterminate = False

    def txt(self, name: str, *, dmarc: bool = False) -> tuple[str, ...]:
        if self._resolver is None:
            return ()
        if name not in self._cache:
            if len(self._cache) >= _MAX_DNS_QUERIES:
                self.indeterminate = True
                self.failed_queries.add(name)
                return ()
            if dmarc:
                self.walk_queries.append(name)
            try:
                answers = self._resolver.resolve_txt(name)
                if (
                    isinstance(answers, str | bytes)
                    or len(answers) > 16
                    or any(not isinstance(item, str) or len(item) > 8192 for item in answers)
                ):
                    raise ValueError("DNS answer limit")
                self._cache[name] = tuple(answers)
            except (OSError, ValueError):
                self.indeterminate = True
                self.failed_queries.add(name)
                self._cache[name] = ()
        return self._cache[name]

    def exists(self, domain: str) -> bool | None:
        # Absence of _dmarc.<domain> is NOT evidence that <domain> is NXDOMAIN.
        if isinstance(self._resolver, _DnsExistence):
            try:
                value = self._resolver.domain_exists(domain)
                if value is None or type(value) is bool:
                    return value
            except OSError:
                pass
        self.indeterminate = True
        return None


def _walk(dns: _Dns, domain: str, *, alignment: bool) -> _Walk:
    """RFC 9989 §4.10. Keep the author query, then at most seven suffixes."""
    labels = domain.split(".")
    domains = [domain, *(".".join(labels[-n:]) for n in range(min(len(labels) - 1, 7), 0, -1))]
    records: list[_DmarcRecord] = []
    indeterminate = False
    for target in domains:
        query = "_dmarc." + target
        record = _dmarc_record(target, dns.txt(query, dmarc=True))
        indeterminate |= query in dns.failed_queries
        if record is None:
            continue
        records.append(record)
        if record.psd in (b"n", b"y") or (target == domain and not alignment):
            break
    if not records:
        return _Walk(domain, None, indeterminate)
    last = records[-1]
    org = last.domain
    if last.psd == b"y" and last.domain != domain:
        org = ".".join(labels[-(last.domain.count(".") + 2) :])
    selected = next((record for record in records if record.domain == domain), None)
    if selected is None:
        selected = next((record for record in records if record.domain == org), None)
    if selected is None and last.psd == b"y":
        selected = last
    return _Walk(org, selected, indeterminate)


def _effective_policy(record: _DmarcRecord, author: str, dns: _Dns) -> Policy | None:
    selected = record.p
    if record.domain != author:
        if record.np is not None:
            exists = dns.exists(author)
            if exists is None and record.np != (record.sp or record.p):
                return None  # A resolver without explicit NXDOMAIN data cannot select the policy.
            selected = record.np if exists is False else record.sp or record.p
        else:
            selected = record.sp or record.p
    if record.test_mode:
        return "quarantine" if selected == "reject" else "none"
    return selected


class _BodyDigest:
    """Canonicalize without buffering a body, arbitrary-length line, or blank tail."""

    def __init__(self, *, relaxed: bool) -> None:
        self.relaxed = relaxed
        self.digest = hashlib.sha256()
        self.size = 0
        self.blank = 0
        self.nonempty = False
        self.space = False

    def _hash(self, data: bytes) -> None:
        self.digest.update(data)
        self.size += len(data)

    def feed(self, data: bytes) -> None:
        if not data:
            return
        if self.relaxed:
            data = _WSP.sub(b" ", data)
            if self.space and not data.startswith(b" "):
                data = b" " + data
            self.space = data.endswith(b" ")
            if self.space:
                data = data[:-1]
        if not data:
            return
        while self.blank:
            count = min(self.blank, CHUNK_BYTES // 2)
            self._hash(b"\r\n" * count)
            self.blank -= count
        self._hash(data)
        self.nonempty = True

    def end_line(self) -> None:
        if self.nonempty:
            self._hash(b"\r\n")
        else:
            self.blank += 1
        self.space = self.nonempty = False

    def finish(self) -> tuple[bytes, int]:
        if self.nonempty:
            self.end_line()
        if not self.relaxed and not self.size:
            self._hash(b"\r\n")
        return self.digest.digest(), self.size


def _body_hashes(stream: BinaryIO, modes: set[bytes]) -> dict[bytes, tuple[bytes, int]]:
    states = {mode: _BodyDigest(relaxed=mode == b"relaxed") for mode in modes}
    if not states:
        return {}
    pending_cr = False
    while data := stream.readline(CHUNK_BYTES):
        if pending_cr:
            data = b"\r" + data
        end = data.endswith(b"\n")
        if end:
            data = data[:-1].removesuffix(b"\r")
        pending_cr = not end and data.endswith(b"\r")
        if pending_cr:
            data = data[:-1]
        for state in states.values():
            state.feed(data)
            if end:
                state.end_line()
    for state in states.values():
        if pending_cr:
            state.feed(b"\r")
    return {mode: state.finish() for mode, state in states.items()}


@dataclass(frozen=True, slots=True)
class _Signature:
    domain: str
    selector: str
    algorithm: bytes
    header_mode: bytes
    body_mode: bytes
    body_hash: bytes
    signature: bytes
    signed_names: tuple[bytes, ...]
    length: int | None
    identity_domain: str


def _b64(value: bytes) -> bytes:
    return base64.b64decode(_BASE64_WS.sub(b"", value), validate=True)


def _numeric_tag(value: bytes) -> int:
    if not 1 <= len(value) <= 76 or not value.isdigit():
        raise ValueError("numeric tag")
    return int(value)


def _signature(
    tags: dict[bytes, bytes],
    signer: _Domain,
    *,
    now_epoch_seconds: int,
) -> _Signature:
    algorithm = tags[b"a"]
    if next(iter(tags), None) != b"v" or tags[b"v"] != b"1":
        raise ValueError("invalid version")
    if algorithm not in (b"rsa-sha256", b"ed25519-sha256"):
        raise ValueError("invalid algorithm")
    if (
        signer.ascii is None
        or signer.findings
        or not tags[b"d"].isascii()
        or tags[b"d"].endswith(b".")
    ):
        raise ValueError("invalid signing domain")
    selector = tags[b"s"].decode("ascii").lower()
    if any(not _SELECTOR.fullmatch(label) for label in selector.split(".")):
        raise ValueError("invalid selector")
    if len(f"{selector}._domainkey.{signer.ascii}") > 253:
        raise ValueError("selector qname too long")
    if b"dns/txt" not in tags.get(b"q", b"dns/txt").split(b":"):
        raise ValueError("unsupported query method")
    header_mode, _, body_mode = tags.get(b"c", b"simple").partition(b"/")
    body_mode = body_mode or b"simple"
    if header_mode not in (b"simple", b"relaxed") or body_mode not in (b"simple", b"relaxed"):
        raise ValueError("invalid canonicalization")
    names = tuple(part.strip(b" \t\r\n").lower() for part in tags[b"h"].split(b":"))
    if b"from" not in names or len(names) > 128 or any(not _NAME.fullmatch(name) for name in names):
        raise ValueError("invalid signed headers")
    if b"x" in tags:
        expires = _numeric_tag(tags[b"x"])
        if expires < now_epoch_seconds or (b"t" in tags and expires <= _numeric_tag(tags[b"t"])):
            raise TimeoutError("expired signature")
    elif b"t" in tags:
        _numeric_tag(tags[b"t"])
    identity_domain = signer.ascii
    if b"i" in tags:
        _, at, identity = tags[b"i"].decode("ascii").rpartition("@")
        if not at:
            raise ValueError("invalid signing identity")
        normalized = _domain(identity)
        if (
            normalized.ascii is None
            or normalized.findings
            or not (
                normalized.ascii == signer.ascii or normalized.ascii.endswith("." + signer.ascii)
            )
        ):
            raise ValueError("invalid signing identity")
        identity_domain = normalized.ascii
    body_hash, signature = _b64(tags[b"bh"]), _b64(tags[b"b"])
    if len(body_hash) != 32 or not 1 <= len(signature) <= 1024:
        raise ValueError("invalid hash or signature length")
    length = _numeric_tag(tags[b"l"]) if b"l" in tags else None
    return _Signature(
        signer.ascii,
        selector,
        algorithm,
        header_mode,
        body_mode,
        body_hash,
        signature,
        names,
        length,
        identity_domain,
    )


def _canonical_header(raw: bytes, mode: bytes) -> bytes:
    if mode == b"simple":
        return raw
    name, _, value = raw.partition(b":")
    return name.rstrip(b" \t").lower() + b":" + _WSP.sub(b" ", _FOLD.sub(b"", value)).strip(b" \t")


def _blank_b(header: _Header) -> bytes:
    name, _, value = header.raw.partition(b":")
    parts = []
    for part in value.split(b";"):
        tag, equals, _ = part.partition(b"=")
        parts.append(tag + equals if equals and tag.strip(b" \t\r\n") == b"b" else part)
    return name + b":" + b";".join(parts)


def _signed_data(
    headers: list[_Header], signature_index: int, spec: _Signature
) -> tuple[bytes, set[int]]:
    pool: dict[bytes, list[int]] = {}
    for index, header in enumerate(headers):
        if index != signature_index:
            pool.setdefault(header.name, []).append(index)
    selected: list[int] = []
    for name in spec.signed_names:
        if indices := pool.get(name):
            selected.append(indices.pop())
    data = b"".join(_canonical_header(headers[i].raw, spec.header_mode) + b"\r\n" for i in selected)
    data += _canonical_header(_blank_b(headers[signature_index]), spec.header_mode)
    return data, set(selected)


def _public_key(dns: _Dns, spec: _Signature) -> ed25519.Ed25519PublicKey | rsa.RSAPublicKey:
    answers = dns.txt(f"{spec.selector}._domainkey.{spec.domain}")
    keys = []
    for answer in answers:
        try:
            tags = _tag_list(answer.encode("ascii"))
        except (ValueError, UnicodeError):
            continue
        if b"p" in tags and tags.get(b"v", b"DKIM1") == b"DKIM1":
            keys.append(tags)
    if len(keys) != 1:
        raise ValueError("missing or ambiguous public key")
    key = keys[0]
    expected = spec.algorithm.split(b"-")[0]
    if (
        key.get(b"k", b"rsa") != expected
        or (b"h" in key and b"sha256" not in key[b"h"].split(b":"))
        or not {b"email", b"*"}.intersection(key.get(b"s", b"*").split(b":"))
        or (b"s" in key.get(b"t", b"").split(b":") and spec.identity_domain != spec.domain)
    ):
        raise ValueError("public key restrictions")
    raw_key = _b64(key[b"p"])
    if expected == b"ed25519":
        return ed25519.Ed25519PublicKey.from_public_bytes(raw_key)
    public_key = serialization.load_der_public_key(raw_key)
    if not isinstance(public_key, rsa.RSAPublicKey) or not 1024 <= public_key.key_size <= 8192:
        raise ValueError("invalid RSA size")
    return public_key


def _verify_dkim(
    headers: list[_Header],
    at: int,
    spec: _Signature,
    body: tuple[bytes, int],
    evidence: DkimEvidence,
    dns: _Dns,
) -> None:
    digest, size = body
    if spec.length is not None and spec.length < size:
        evidence["status"] = "PARTIAL_BODY_LENGTH"
        evidence["partial_body_length_rejected"] = True
        return
    if (spec.length is not None and spec.length > size) or not hmac.compare_digest(
        digest, spec.body_hash
    ):
        evidence["status"] = "BODY_HASH_MISMATCH"
        return
    signed, selected = _signed_data(headers, at, spec)
    try:
        key = _public_key(dns, spec)
        if isinstance(key, ed25519.Ed25519PublicKey):
            key.verify(spec.signature, hashlib.sha256(signed).digest())
        else:
            key.verify(spec.signature, signed, padding.PKCS1v15(), hashes.SHA256())
    except InvalidSignature:
        evidence["status"] = "SIGNATURE_MISMATCH"
        return
    except (ValueError, UnsupportedAlgorithm, binascii.Error):
        evidence["status"] = "INVALID_OR_UNAVAILABLE_PUBLIC_KEY"
        return
    evidence["status"] = "PASS"
    for field in sorted(_UNSUB_FIELDS):
        indices = [i for i, header in enumerate(headers) if header.name == field]
        if len(indices) == 1 and indices[0] in selected:
            evidence["covered_unsubscribe_fields"].append(field.decode("ascii"))


def _evidence_for_signatures(
    headers: list[_Header],
    stream: BinaryIO,
    dns: _Dns,
    now_epoch_seconds: int,
) -> tuple[list[DkimEvidence], int]:
    results: list[DkimEvidence] = []
    prepared: list[tuple[int, _Signature, DkimEvidence]] = []
    flagged = 0
    for at, header in enumerate(headers):
        if header.name != b"dkim-signature":
            continue
        if len(results) >= _MAX_SIGNATURES:
            break
        evidence: DkimEvidence = {
            "signing_domain": None,
            "algorithm": None,
            "status": "INVALID_SIGNATURE_TAGS",
            "aligned": False,
            "partial_body_length_rejected": False,
            "body_length_tag": None,
            "covered_unsubscribe_fields": [],
        }
        results.append(evidence)
        try:
            tags = _tag_list(header.value)
            signer = _domain(tags[b"d"].decode("utf-8"))
            flagged += bool(signer.findings)
            evidence["signing_domain"] = signer.ascii
            algorithm = tags.get(b"a", b"")
            if algorithm in (b"rsa-sha256", b"ed25519-sha256"):
                evidence["algorithm"] = algorithm.decode("ascii")
            if b"l" in tags:
                evidence["body_length_tag"] = _numeric_tag(tags[b"l"])
            spec = _signature(tags, signer, now_epoch_seconds=now_epoch_seconds)
        except TimeoutError:
            evidence["status"] = "EXPIRED_SIGNATURE"
        except (KeyError, ValueError, binascii.Error):
            continue
        else:
            prepared.append((at, spec, evidence))
    hashes_by_mode = _body_hashes(stream, {spec.body_mode for _, spec, _ in prepared})
    for at, spec, evidence in prepared:
        _verify_dkim(headers, at, spec, hashes_by_mode[spec.body_mode], evidence, dns)
    return results, flagged


def _alignment(
    headers: list[_Header],
    author: _Domain,
    dkim: list[DkimEvidence],
    dns: _Dns,
) -> tuple[DmarcEvidence, bool]:
    domain = author.ascii
    # Do not disclose an invalid/suspicious sender to external DNS.
    walk = _walk(dns, domain, alignment=False) if domain and not author.findings else None
    record = walk.policy if walk else None
    org, effective, unsubscribe = None, None, False
    if record is not None and domain is not None and walk is not None and not walk.indeterminate:
        effective = _effective_policy(record, domain, dns)
        passing = [item for item in dkim if item["status"] == "PASS"]
        relaxed = record.adkim == "r"
        author_org = _walk(dns, domain, alignment=True) if relaxed and passing else walk
        if not author_org.indeterminate:
            org = author_org.organizational_domain
        present = {
            field.decode("ascii")
            for field in _UNSUB_FIELDS
            if any(header.name == field for header in headers)
        }
        for item in passing:
            signer = item["signing_domain"]
            item["aligned"] = signer == domain
            if signer is not None and signer != domain and relaxed and org is not None:
                signer_org = _walk(dns, signer, alignment=True)
                item["aligned"] = (
                    not signer_org.indeterminate and signer_org.organizational_domain == org
                )
            unsubscribe |= (
                bool(present)
                and item["aligned"]
                and set(item["covered_unsubscribe_fields"]) == present
            )
    return (
        {
            "tree_walk_queries": dns.walk_queries,
            "policy_domain": record.domain if record is not None else None,
            "organizational_domain": org,
            "effective_policy": effective,
            "adkim": record.adkim if record is not None else None,
            "aligned_dkim": any(item["aligned"] for item in dkim),
            "dns_indeterminate": dns.indeterminate,
        },
        unsubscribe,
    )


def _verify_stream(
    stream: BinaryIO,
    *,
    dns_resolver: DnsTxtResolver | None,
    trusted_authserv_ids: Sequence[str],
    offline: bool,
    now_epoch_seconds: int | None,
) -> AuthVerification:
    if now_epoch_seconds is None:
        now_epoch_seconds = time_ns() // 1_000_000_000
    if type(now_epoch_seconds) is not int or now_epoch_seconds < 0:
        raise PfoError("VALIDATION_ERROR", "Instante de verificação inválido.")
    headers = _read_headers(stream)
    author = _author_domain(headers)
    dns = _Dns(dns_resolver)
    dkim, flagged = _evidence_for_signatures(headers, stream, dns, now_epoch_seconds)
    dmarc, unsubscribe = _alignment(headers, author, dkim, dns)

    result: DomainAuth = "CLAIM_UNVERIFIED"
    if author.findings:
        result = "IDN_CONFUSABLE"
    elif dmarc["aligned_dkim"]:
        result = "VERIFIED_PASS"
    elif not dns.indeterminate:
        if dkim and dmarc["effective_policy"] == "reject":
            result = "HARD_FAIL"
        elif dkim and dmarc["effective_policy"] in ("quarantine", "none"):
            result = "SOFT_FAIL"
    return {
        "domain_auth": result,
        "observed_at_delivery": _claims(headers, trusted_authserv_ids, offline=offline),
        "cryptographically_verified": {"dkim": dkim, "dmarc": dmarc},
        "heuristic": {
            "author_domain": author.ascii,
            "author_idn_findings": list(author.findings),
            "signing_domains_flagged": flagged,
            "malformed_or_missing_from": author.ascii is None,
        },
        "unsub_dkim_aligned": unsubscribe and result == "VERIFIED_PASS",
    }


def verify_raw_mime_auth(
    raw_mime: bytes,
    *,
    dns_resolver: DnsTxtResolver | None = None,
    trusted_authserv_ids: Sequence[str] = (),
    offline: bool = True,
    now_epoch_seconds: int | None = None,
) -> AuthVerification:
    """Check MIME without side effects except queries made by the injected resolver.

    Set offline=False only at a trusted ingress that removed untrusted
    Authentication-Results impersonating its configured authserv IDs. Even then,
    those results are observations, not proof used for the DKIM/DMARC decision.
    A resolver may expose domain_exists(name) to distinguish NXDOMAIN for np=.
    """
    if not isinstance(raw_mime, bytes):
        raise PfoError("VALIDATION_ERROR", "A verificação exige MIME em bytes.")
    with io.BytesIO(raw_mime) as stream:
        return _verify_stream(
            stream,
            dns_resolver=dns_resolver,
            trusted_authserv_ids=trusted_authserv_ids,
            offline=offline,
            now_epoch_seconds=now_epoch_seconds,
        )


def verify_message_auth(
    conn: sqlite3.Connection,
    base_dir: str | Path,
    *,
    profile_id: str,
    message_pk: str,
    dns_resolver: DnsTxtResolver | None = None,
    trusted_authserv_ids: Sequence[str] = (),
    now_epoch_seconds: int | None = None,
) -> AuthVerification:
    """Read and verify a profile's sealed MIME, then persist only the signal and audit."""
    if profile_id not in ("PF", "PJ"):
        raise PfoError("VALIDATION_ERROR", "profile_id deve ser PF ou PJ.")
    require_active_context(conn, profile_id)
    row = conn.execute(
        """SELECT m.blob_rel_path, m.raw_sha256, a.provider
        FROM mail_messages m
        JOIN mail_accounts a ON a.account_id=m.account_id AND a.profile_id=m.profile_id
        WHERE m.profile_id=? AND m.message_pk=?""",
        (profile_id, message_pk),
    ).fetchone()
    if row is None:
        raise PfoError(
            "SECURITY_ERROR",
            "Mensagem indisponível no perfil autorizado.",
            details={"code": "DLP_PROFILE_BOUNDARY"},
        )
    path, digest, provider = (str(value) for value in row)
    with open_blob_stream(base_dir, profile_id=profile_id, blob_rel_path=path) as stream:
        content_hash = hashlib.sha256()
        while block := stream.read(CHUNK_BYTES):
            content_hash.update(block)
        if not hmac.compare_digest(content_hash.hexdigest(), digest):
            raise PfoError("INTEGRITY_ERROR", "O blob MIME não corresponde ao hash de ingestão.")
        stream.seek(0)
        result = _verify_stream(
            stream,
            dns_resolver=dns_resolver,
            trusted_authserv_ids=trusted_authserv_ids,
            offline=provider == "offline_eml",
            now_epoch_seconds=now_epoch_seconds,
        )
    with transaction(conn, immediate=True):
        require_active_context(conn, profile_id)
        updated = conn.execute(
            """UPDATE mail_messages SET unsub_dkim_aligned=?
            WHERE profile_id=? AND message_pk=? AND raw_sha256=? AND blob_rel_path=?""",
            (result["unsub_dkim_aligned"], profile_id, message_pk, digest, path),
        )
        if updated.rowcount != 1:
            raise PfoError("INTEGRITY_ERROR", "A referência MIME mudou desde a leitura.")
        record_mail_audit(
            conn,
            profile_id=profile_id,
            entity_type="mail_message",
            entity_id=message_pk,
            action="AUTH_VERIFIED",
            actor="system",
            details={
                "domain_auth": result["domain_auth"],
                "unsub_dkim_aligned": result["unsub_dkim_aligned"],
                "dkim_count": len(result["cryptographically_verified"]["dkim"]),
                "observed_claims_count": len(result["observed_at_delivery"]),
            },
        )
    return result
