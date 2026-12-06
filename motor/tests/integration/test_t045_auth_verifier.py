"""TC-042 and TC-043 with ephemeral keys and an offline DNS fixture."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa

from pfo.core.contexts import init_system
from pfo.core.errors import PfoError
from pfo.mail_guard import (
    ensure_mail_account,
    ingest_eml_path,
    verify_message_auth,
    verify_raw_mime_auth,
)
from pfo.mail_guard.blob_store import CHUNK_BYTES, read_blob_path
from pfo.storage.db import connect
from pfo.storage.migrator import apply_migrations

_NOW = 1_796_377_600
_AUTHOR = "corp.example"
_BODY = b" First \tline \t\r\n\r\nsecond\r\n\r\n"
_UNSUB = b"List-Unsubscribe: <https://fixture.invalid/off>\r\n"
_ONECLICK = b"List-Unsubscribe-Post: List-Unsubscribe=One-Click\r\n"
_Key = rsa.RSAPrivateKey | ed25519.Ed25519PrivateKey


class _DnsFixture:
    def __init__(
        self,
        records: dict[str, tuple[str, ...]],
        *,
        existing: dict[str, bool] | None = None,
        failing: frozenset[str] = frozenset(),
    ) -> None:
        self.records = records
        self.queries: list[str] = []
        self.existence_checks: list[str] = []
        self.existing = existing or {}
        self.failing = failing

    def resolve_txt(self, domain: str) -> Sequence[str]:
        self.queries.append(domain)
        if domain in self.failing:
            raise TimeoutError("offline fixture timeout")
        return self.records.get(domain, ())

    def domain_exists(self, domain: str) -> bool | None:
        self.existence_checks.append(domain)
        return self.existing.get(domain)


@pytest.fixture(scope="module")
def keys() -> dict[str, _Key]:
    return {
        "rsa-sha256": rsa.generate_private_key(public_exponent=65537, key_size=2048),
        "ed25519-sha256": ed25519.Ed25519PrivateKey.generate(),
    }


def _rr(key: _Key) -> str:
    pub = key.public_key()
    if isinstance(pub, ed25519.Ed25519PublicKey):
        raw, kind = pub.public_bytes_raw(), "ed25519"
    else:
        raw = pub.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.PKCS1)
        kind = "rsa"
    return f"v=DKIM1; k={kind}; p={base64.b64encode(raw).decode('ascii')}"


def _wire(
    domain: str = _AUTHOR,
    *,
    body: bytes = _BODY,
    headers: bytes = b"",
) -> bytes:
    return (
        f"From: Fixture <sender@{domain}>\r\n".encode()
        + b"sUbject:  Fixture\t subject \r\n\tcontinued\t \r\n"
        + headers
        + b"\r\n"
        + body
    )


def _sign(
    message: bytes,
    key: _Key,
    *,
    signer: str = _AUTHOR,
    mode: str = "relaxed/relaxed",
    header_names: tuple[bytes, ...] = (b"from", b"subject"),
    length: int | None = None,
    expiry: int | None = None,
) -> bytes:
    # This test-only signer uses a whole-buffer reference calculation, not the
    # verifier's streaming code. Keys are generated in memory for reserved names.
    hmode, bmode = mode.split("/")
    headers, _, body = message.partition(b"\r\n\r\n")
    lines = body.split(b"\r\n")
    if bmode == "relaxed":
        lines = [re.sub(rb"[ \t]+", b" ", line.rstrip(b" \t")) for line in lines]
    while lines and lines[-1] == b"":
        lines.pop()
    canonical_body = b"\r\n".join(lines) + (b"\r\n" if lines or bmode == "simple" else b"")
    canonical_body = canonical_body if length is None else canonical_body[:length]
    bh = base64.b64encode(hashlib.sha256(canonical_body).digest())
    algorithm = b"rsa-sha256" if isinstance(key, rsa.RSAPrivateKey) else b"ed25519-sha256"
    tags = (
        b"DKIM-Signature: v=1; a="
        + algorithm
        + b"; c="
        + mode.encode()
        + b";\r\n d="
        + signer.encode()
        + b"; s=fixture; h="
        + b" : ".join(header_names)
        + b";\r\n bh="
        + bh
        + b"; t="
        + str(_NOW - 100).encode()
        + b"; "
    )
    if length is not None:
        tags += f"l={length}; ".encode()
    if expiry is not None:
        tags += f"x={expiry}; ".encode()
    tags += b"b="

    def canonical_header(field: bytes) -> bytes:
        if hmode == "simple":
            return field
        name, value = field.split(b":", 1)
        return name.lower().strip() + b":" + b" ".join(value.replace(b"\r\n", b"").split())

    fields = re.split(rb"\r\n(?=[!-9;-~]+:)", headers)
    fields = [value for value in reversed(fields)]
    digest_input = b""
    for name in header_names:
        index = next(
            (i for i, field in enumerate(fields) if field.split(b":", 1)[0].lower() == name),
            None,
        )
        if index is not None:
            digest_input += canonical_header(fields.pop(index)) + b"\r\n"
    digest_input += canonical_header(tags)
    if isinstance(key, rsa.RSAPrivateKey):
        btag = key.sign(digest_input, padding.PKCS1v15(), hashes.SHA256())
    else:
        btag = key.sign(hashlib.sha256(digest_input).digest())
    encoded = base64.b64encode(btag)
    folded = b"\r\n\t".join(encoded[i : i + 48] for i in range(0, len(encoded), 48))
    return tags + folded + b"\r\n" + message


def _resolver(
    key: _Key,
    *,
    signer: str = _AUTHOR,
    record: str = "v=DMARC1; p=reject; adkim=s",
) -> _DnsFixture:
    return _DnsFixture({f"fixture._domainkey.{signer}": (_rr(key),), f"_dmarc.{signer}": (record,)})


def test_tc042_offline_delivery_header_is_only_an_observation() -> None:
    raw = _wire(
        headers=(
            b"Authentication-Results: mx.evil.example; dkim=pass; dmarc=pass\r\n"
            b'Authentication-Results: relay.example; spf=pass smtp.mailfrom="x; dmarc=pass";'
            b" (comment; dkim=pass) unknown=pass\r\n"
        )
    )
    offline = verify_raw_mime_auth(raw, trusted_authserv_ids=("mx.evil.example",))
    assert offline["domain_auth"] == "CLAIM_UNVERIFIED"
    observed = offline["observed_at_delivery"]
    assert observed == [
        {
            "authserv_id": "mx.evil.example",
            "trusted_boundary": False,
            "methods": {"dkim": "pass", "dmarc": "pass"},
        },
        {"authserv_id": "relay.example", "trusted_boundary": False, "methods": {"spf": "pass"}},
    ]
    assert offline["cryptographically_verified"]["dkim"] == []
    remote = verify_raw_mime_auth(raw, offline=False, trusted_authserv_ids=("relay.example",))
    assert remote["observed_at_delivery"][1]["trusted_boundary"] is True
    assert remote["observed_at_delivery"][0]["trusted_boundary"] is False
    assert remote["domain_auth"] == "CLAIM_UNVERIFIED"


@pytest.mark.parametrize("algorithm", ["rsa-sha256", "ed25519-sha256"])
@pytest.mark.parametrize(
    "mode", ["simple/simple", "relaxed/relaxed", "simple/relaxed", "relaxed/simple"]
)
def test_tc043_real_dkim_and_dmarc(keys: dict[str, _Key], algorithm: str, mode: str) -> None:
    key = keys[algorithm]
    signed = _sign(
        _wire(headers=_UNSUB + _ONECLICK),
        key,
        mode=mode,
        header_names=(b"from", b"subject", b"list-unsubscribe", b"list-unsubscribe-post"),
    )
    dns = _resolver(key)
    result = verify_raw_mime_auth(signed, dns_resolver=dns, now_epoch_seconds=_NOW)
    assert result["domain_auth"] == "VERIFIED_PASS"
    assert result["unsub_dkim_aligned"] is True
    proof = result["cryptographically_verified"]
    assert proof["dkim"][0]["status"] == "PASS"
    assert proof["dkim"][0]["algorithm"] == algorithm
    assert proof["dmarc"]["policy_domain"] == _AUTHOR
    assert proof["dmarc"]["effective_policy"] == "reject"
    assert proof["dmarc"]["tree_walk_queries"] == ["_dmarc.corp.example"]
    # The same MIME stored with local LF line endings corresponds to wire CRLF.
    assert (
        verify_raw_mime_auth(
            signed.replace(b"\r\n", b"\n"), dns_resolver=dns, now_epoch_seconds=_NOW
        )["domain_auth"]
        == "VERIFIED_PASS"
    )


@pytest.mark.parametrize(
    ("policy", "state"),
    [("reject", "HARD_FAIL"), ("quarantine", "SOFT_FAIL"), ("none", "SOFT_FAIL")],
)
def test_tampered_body_header_and_partial_length(
    keys: dict[str, _Key], policy: str, state: str
) -> None:
    key = keys["ed25519-sha256"]
    dns = _resolver(key, record=f"v=DMARC1; p={policy}; adkim=s")
    signed = _sign(_wire(), key)
    for tampered, reason in (
        (signed.replace(b"second", b"changed"), "BODY_HASH_MISMATCH"),
        (signed.replace(b"subject \r\n", b"altered \r\n"), "SIGNATURE_MISMATCH"),
    ):
        result = verify_raw_mime_auth(tampered, dns_resolver=dns, now_epoch_seconds=_NOW)
        assert result["domain_auth"] == state
        assert result["cryptographically_verified"]["dkim"][0]["status"] == reason

    whole_body = b"original\r\n"
    exact = _sign(_wire(body=whole_body), key, length=len(whole_body))
    assert (
        verify_raw_mime_auth(exact, dns_resolver=dns, now_epoch_seconds=_NOW)["domain_auth"]
        == "VERIFIED_PASS"
    )
    partial = verify_raw_mime_auth(
        exact + b"extra fixture text\r\n", dns_resolver=dns, now_epoch_seconds=_NOW
    )
    assert partial["domain_auth"] == state
    evidence = partial["cryptographically_verified"]["dkim"][0]
    assert evidence["partial_body_length_rejected"] is True
    assert evidence["body_length_tag"] == len(whole_body)
    assert evidence["status"] == "PARTIAL_BODY_LENGTH"


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b" \t\r\n\r\n",
        b"a" * (CHUNK_BYTES - 1) + b"\r\n \tb",
        b"a" * (CHUNK_BYTES - 1) + b" \t b \r\n \t",
    ],
    ids=["empty", "blank", "split-crlf", "split-wsp"],
)
@pytest.mark.parametrize("mode", ["simple/simple", "relaxed/relaxed"])
def test_streaming_canonicalization_against_buffered_reference(
    keys: dict[str, _Key], body: bytes, mode: str
) -> None:
    key = keys["ed25519-sha256"]
    signed = _sign(_wire(body=body), key, mode=mode)
    assert (
        verify_raw_mime_auth(signed, dns_resolver=_resolver(key), now_epoch_seconds=_NOW)[
            "domain_auth"
        ]
        == "VERIFIED_PASS"
    )


def test_expired_signature_requires_valid_from_and_dns(keys: dict[str, _Key]) -> None:
    key = keys["ed25519-sha256"]
    expired = _sign(_wire(), key, expiry=_NOW - 1)
    result = verify_raw_mime_auth(expired, dns_resolver=_resolver(key), now_epoch_seconds=_NOW)
    assert result["domain_auth"] == "HARD_FAIL"
    assert result["cryptographically_verified"]["dkim"][0]["status"] == "EXPIRED_SIGNATURE"
    missing = _sign(_wire(), key, header_names=(b"subject",))
    assert (
        verify_raw_mime_auth(missing, dns_resolver=_resolver(key), now_epoch_seconds=_NOW)[
            "domain_auth"
        ]
        == "HARD_FAIL"
    )
    signed = _sign(_wire(), key)
    duplicate_from = b"From: Other <second@corp.example>\r\n" + signed
    assert (
        verify_raw_mime_auth(duplicate_from, dns_resolver=_resolver(key), now_epoch_seconds=_NOW)[
            "domain_auth"
        ]
        == "CLAIM_UNVERIFIED"
    )
    dns = _resolver(key)
    no_dns = _DnsFixture(dns.records, failing=frozenset({"_dmarc.corp.example"}))
    result = verify_raw_mime_auth(signed, dns_resolver=no_dns, now_epoch_seconds=_NOW)
    assert result["domain_auth"] == "CLAIM_UNVERIFIED"
    assert result["cryptographically_verified"]["dmarc"]["dns_indeterminate"] is True


def test_tc043_rfc9989_walk_label_limit_policy_and_alignment(keys: dict[str, _Key]) -> None:
    key = keys["ed25519-sha256"]
    author = "a.b.c.d.e.f.g.h.i.j.sub.corp.example"
    signer = "mail.corp.example"
    records = {
        f"fixture._domainkey.{signer}": (_rr(key),),
        "_dmarc.corp.example": ("v=DMARC1; p=reject; sp=quarantine; adkim=r",),
        "_dmarc.example": ("v=DMARC1; p=reject; psd=y",),
    }
    dns = _DnsFixture(records)
    signed = _sign(_wire(author), key, signer=signer)
    result = verify_raw_mime_auth(signed, dns_resolver=dns, now_epoch_seconds=_NOW)
    proof = result["cryptographically_verified"]["dmarc"]
    assert result["domain_auth"] == "VERIFIED_PASS"
    assert proof["policy_domain"] == proof["organizational_domain"] == "corp.example"
    assert proof["effective_policy"] == "quarantine"
    assert proof["tree_walk_queries"] == [
        f"_dmarc.{author}",
        "_dmarc.g.h.i.j.sub.corp.example",
        "_dmarc.h.i.j.sub.corp.example",
        "_dmarc.i.j.sub.corp.example",
        "_dmarc.j.sub.corp.example",
        "_dmarc.sub.corp.example",
        "_dmarc.corp.example",
        "_dmarc.example",
        "_dmarc.mail.corp.example",
    ]
    assert (
        len([query for query in proof["tree_walk_queries"] if query != "_dmarc.mail.corp.example"])
        == 8
    )
    assert len(dns.queries) == len(set(dns.queries))

    records["_dmarc.corp.example"] = ("v=DMARC1; p=reject; sp=quarantine; adkim=s",)
    strict = verify_raw_mime_auth(signed, dns_resolver=_DnsFixture(records), now_epoch_seconds=_NOW)
    assert strict["domain_auth"] == "SOFT_FAIL"
    assert strict["cryptographically_verified"]["dmarc"]["aligned_dkim"] is False


def test_independent_signature_timeout_does_not_invalidate_proven_alignment(
    keys: dict[str, _Key],
) -> None:
    original = keys["rsa-sha256"]
    unrelated = keys["ed25519-sha256"]
    signed = _sign(_sign(_wire(), original), unrelated, signer="unrelated.example")
    dns = _DnsFixture(
        _resolver(original).records,
        failing=frozenset({"fixture._domainkey.unrelated.example"}),
    )
    result = verify_raw_mime_auth(signed, dns_resolver=dns, now_epoch_seconds=_NOW)
    assert result["domain_auth"] == "VERIFIED_PASS"
    assert result["cryptographically_verified"]["dmarc"]["dns_indeterminate"] is True
    assert [item["status"] for item in result["cryptographically_verified"]["dkim"]] == [
        "INVALID_OR_UNAVAILABLE_PUBLIC_KEY",
        "PASS",
    ]


@pytest.mark.parametrize(
    ("exists", "policy"), [(True, "quarantine"), (False, "reject"), (None, None)]
)
def test_psd_policy_never_aligns_organizations_and_uses_np_only_with_nxdomain(
    keys: dict[str, _Key],
    exists: bool | None,
    policy: str | None,
) -> None:
    key = keys["ed25519-sha256"]
    author, signer = "sub.corp.example", "mail.other.example"
    dns = _DnsFixture(
        {
            f"fixture._domainkey.{signer}": (_rr(key),),
            "_dmarc.example": ("v=DMARC1; p=none; sp=quarantine; np=reject; psd=y",),
        },
        existing={} if exists is None else {author: exists},
    )
    result = verify_raw_mime_auth(
        _sign(_wire(author), key, signer=signer), dns_resolver=dns, now_epoch_seconds=_NOW
    )
    proof = result["cryptographically_verified"]["dmarc"]
    assert proof["policy_domain"] == "example" and proof["organizational_domain"] == "corp.example"
    assert proof["effective_policy"] == policy
    assert proof["aligned_dkim"] is False
    assert result["domain_auth"] != "VERIFIED_PASS"
    assert dns.existence_checks == [author]


def test_multiple_dmarc_records_are_discarded_and_psd_n_stops_walk(keys: dict[str, _Key]) -> None:
    key = keys["ed25519-sha256"]
    dns = _DnsFixture(
        {
            "fixture._domainkey.corp.example": (_rr(key),),
            "_dmarc.sub.corp.example": ("v=DMARC1; p=none", "v=DMARC1; p=reject"),
            "_dmarc.corp.example": ("v=DMARC1; p=reject; psd=n; t=y",),
            "_dmarc.example": ("v=DMARC1; p=reject; psd=y",),
        }
    )
    signed = _sign(_wire("sub.corp.example"), key)
    result = verify_raw_mime_auth(signed, dns_resolver=dns, now_epoch_seconds=_NOW)
    assert result["domain_auth"] == "VERIFIED_PASS"
    policy_proof = result["cryptographically_verified"]["dmarc"]
    assert policy_proof["effective_policy"] == "quarantine"
    assert policy_proof["tree_walk_queries"] == ["_dmarc.sub.corp.example", "_dmarc.corp.example"]


@pytest.mark.parametrize("presentation", ["punycode", "unicode", "bidi", "zero-width", "greek"])
def test_tc043_uts39_idn_detection(keys: dict[str, _Key], presentation: str) -> None:
    key = keys["ed25519-sha256"]
    label = "fixtur\u0435"  # Cyrillic e among Latin letters.
    signer = "xn--" + label.encode("punycode").decode("ascii") + ".example"
    domain = {
        "punycode": signer,
        "unicode": label + ".example",
        "bidi": "fixtur\u202ee.example",
        "zero-width": "f\u200bixture.example",
        "greek": "f\u03b9xture.example",
    }[presentation]
    result = verify_raw_mime_auth(
        _sign(_wire(domain), key, signer=signer),
        dns_resolver=_resolver(key, signer=signer),
        now_epoch_seconds=_NOW,
    )
    assert result["domain_auth"] == "IDN_CONFUSABLE"
    assert result["heuristic"]["author_idn_findings"]
    assert result["heuristic"]["signing_domains_flagged"] == 1
    assert result["unsub_dkim_aligned"] is False


def test_latin_idn_is_not_flagged_and_unsigned_unsub_cannot_ride_signature(
    keys: dict[str, _Key],
) -> None:
    key = keys["ed25519-sha256"]
    signer = "xn--mnich-kva.example"
    for headers in (_UNSUB + _ONECLICK, _UNSUB + _UNSUB):
        signed = _sign(
            _wire("münich.example", headers=headers),
            key,
            signer=signer,
            header_names=(b"from", b"subject", b"list-unsubscribe"),
        )
        result = verify_raw_mime_auth(
            signed, dns_resolver=_resolver(key, signer=signer), now_epoch_seconds=_NOW
        )
        assert result["domain_auth"] == "VERIFIED_PASS"
        assert result["unsub_dkim_aligned"] is False


@pytest.fixture
def bank(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, Path]]:
    with closing(connect(tmp_path / "pfo.db")) as conn:
        apply_migrations(conn)
        init_system(conn, contexts=["PF", "PJ"])
        yield conn, tmp_path


def test_verify_ingested_eml_audit_profile_boundary_and_clear_stale_flag(
    keys: dict[str, _Key],
    bank: tuple[sqlite3.Connection, Path],
) -> None:
    conn, base = bank
    key = keys["rsa-sha256"]
    account = ensure_mail_account(conn, profile_id="PF", email_address="owner@fixture.invalid")
    source = base / "message.eml"
    marker = b"private-fixture-sentinel-08264426"
    raw = _wire(
        headers=_UNSUB + b"Authentication-Results: mx.fixture.invalid; dmarc=pass\r\n", body=marker
    )
    source.write_bytes(_sign(raw, key, header_names=(b"from", b"subject", b"list-unsubscribe")))
    ingested = ingest_eml_path(conn, base, profile_id="PF", account_id=account, path=source)
    target = ingested["message_pk"]
    dns = _resolver(key)
    proof = verify_message_auth(
        conn,
        base,
        profile_id="PF",
        message_pk=target,
        dns_resolver=dns,
        trusted_authserv_ids=("mx.fixture.invalid",),
        now_epoch_seconds=_NOW,
    )
    assert proof["domain_auth"] == "VERIFIED_PASS"
    assert proof["observed_at_delivery"][0]["trusted_boundary"] is False
    assert proof["unsub_dkim_aligned"] is True
    assert conn.execute("SELECT unsub_dkim_aligned FROM mail_messages").fetchone()[0] == 1

    checked = len(dns.queries)
    with pytest.raises(PfoError) as denied:
        verify_message_auth(conn, base, profile_id="PJ", message_pk=target, dns_resolver=dns)
    assert denied.value.code == "SECURITY_ERROR"
    assert len(dns.queries) == checked

    assert (
        verify_message_auth(conn, base, profile_id="PF", message_pk=target)["domain_auth"]
        == "CLAIM_UNVERIFIED"
    )
    assert conn.execute("SELECT unsub_dkim_aligned FROM mail_messages").fetchone()[0] == 0
    audit = conn.execute(
        """SELECT profile_id, actor, details_json FROM mail_audit_events
        WHERE action='AUTH_VERIFIED' AND entity_id=? ORDER BY rowid""",
        (target,),
    ).fetchall()
    assert len(audit) == 2
    assert [json.loads(row[2])["domain_auth"] for row in audit] == [
        "VERIFIED_PASS",
        "CLAIM_UNVERIFIED",
    ]
    assert all(
        tuple(row)[:2] == ("PF", "system") and marker.decode() not in row[2] for row in audit
    )
    path = conn.execute("SELECT blob_rel_path FROM mail_messages").fetchone()[0]
    read_blob_path(base, profile_id="PF", blob_rel_path=path).write_bytes(b"altered blob")
    with pytest.raises(PfoError) as integrity:
        verify_message_auth(conn, base, profile_id="PF", message_pk=target, dns_resolver=dns)
    assert integrity.value.code == "INTEGRITY_ERROR"
    assert len(dns.queries) == checked
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM mail_audit_events WHERE action='AUTH_VERIFIED'"
        ).fetchone()[0]
        == 2
    )
