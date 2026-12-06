"""TC-041 and TC-050A offline ingestion regressions."""

from __future__ import annotations

import base64
import hashlib
import io
import sqlite3
import tracemalloc
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

import pytest
from pypdf import PdfWriter

from pfo.core.contexts import init_system
from pfo.core.errors import PfoError
from pfo.mail_guard import (
    IngestionResult,
    correlate_business_key,
    ensure_mail_account,
    ingest_eml_path,
    ingest_mbox_path,
    ingest_mbox_stream,
    ingest_raw_mime_stream,
)
from pfo.mail_guard.blob_store import CHUNK_BYTES, open_blob_stream
from pfo.storage.db import connect
from pfo.storage.migrator import apply_migrations

_ENVELOPE = b"From fixture@offline.invalid Fri Dec  4 09:00:00 2026\n"
_LOCKED_PDF = (
    b"%PDF-1.7\r\n1 0 obj\r\n<< /Length 1 >>\r\nendobj\r\n"
    b"trailer\r\n<< /Size 2 /Encrypt 1 0 R >>\r\n%%EOF"
)
_BODY = b"unindexed-fixture-body-8316706"
_ID = "<same-thread@fixture.invalid>"


@pytest.fixture
def bank(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, Path]]:
    path = tmp_path / "pfo.db"
    with closing(connect(path)) as conn:
        apply_migrations(conn)
        init_system(conn, contexts=["PF", "PJ"])
        yield conn, path


def _ensure(conn: sqlite3.Connection, profile: str) -> str:
    return ensure_mail_account(
        conn,
        profile_id=profile,
        provider="gmail",
        email_address="owner@Fixture.invalid",
        retention_days=91,
        supports_sent_check=True,
    )


def _message(subject: bytes = b"Offline\r\n", *, body: bytes = _BODY) -> bytes:
    return (
        b"From: Test <sender@fixture.invalid>\r\n"
        b"Date: Fri, 4 Dec 2026 06:00:00 -0300\r\n"
        b"Message-ID: " + _ID.encode("ascii") + b"\r\n"
        b"Subject: "
        + subject
        + b"List-Unsubscribe: <https://example.invalid/opt-out>\r\n"
        + b"\r\n"
        + body
    )


def _multipart(subject: bytes = b"Nota da corretora\r\n") -> bytes:
    headers = _message(subject, body=b"").removesuffix(b"\r\n")
    return (
        headers + b"Content-Type: multipart/mixed; boundary=outer\r\n\r\n"
        b"untrusted preamble\r\n--outer\r\n"
        b"Content-Type: multipart/alternative; boundary=inner\r\n\r\n"
        b"--inner\r\nContent-Type: text/plain\r\n\r\n"
        + _BODY
        + b"\r\n--inner\r\nContent-Type: text/html\r\n\r\n"
        b"<script>inactive()</script>\r\n--inner--\r\n"
        b"--outer\r\nContent-Type: application/octet-stream\r\n"
        b'Content-Disposition: attachment; filename="../../e\x00vil.pdf"\r\n'
        b"Content-Transfer-Encoding: base64\r\n\r\n"
        + base64.encodebytes(_LOCKED_PDF).replace(b"\n", b"\r\n")
        + b"--outer\r\nContent-Type: application/octet-stream; name=opaque.txt\r\n"
        b"Content-Transfer-Encoding: quoted-printable\r\n\r\n"
        b'<?xml version=3D"1.0"?>\r\n<fixture>opaque</fixture>\r\n'
        b"--outer\r\nContent-Type: text/calendar\r\n\r\n"
        b"BEGIN:VCALENDAR\r\nDESCRIPTION:inert\r\nEND:VCALENDAR\r\n"
        b"--outer\r\nContent-Type: application/octet-stream\r\n\r\n"
        b"PK\x03\x04not-parsed-zip\r\n"
        b"--outer--\r\nepilogue\r\n"
    )


def _ingest(
    conn: sqlite3.Connection,
    path: Path,
    account: str,
    raw: bytes,
    *,
    profile: str = "PF",
    provider_id: str | None = None,
) -> IngestionResult:
    return ingest_raw_mime_stream(
        conn,
        path.parent,
        profile_id=profile,
        account_id=account,
        stream=io.BytesIO(raw),
        provider_msg_id=provider_id,
    )


def _blob(conn: sqlite3.Connection, path: Path, result: IngestionResult) -> bytes:
    row = conn.execute(
        "SELECT profile_id, blob_rel_path FROM mail_messages WHERE message_pk=?",
        (result["message_pk"],),
    ).fetchone()
    with open_blob_stream(path.parent, profile_id=row[0], blob_rel_path=row[1]) as blob:
        return blob.read()


def test_eml_metadata_opaque_mime_and_audit(bank: tuple[sqlite3.Connection, Path]) -> None:
    conn, db = bank
    account = _ensure(conn, "PF")
    assert (
        ensure_mail_account(
            conn, profile_id="PF", provider="gmail", email_address="owner@fixture.invalid"
        )
        == account
    )
    assert tuple(
        conn.execute(
            "SELECT retention_days, supports_sent_check FROM mail_accounts WHERE account_id=?",
            (account,),
        ).fetchone()
    ) == (91, 1)
    source = db.parent / "message.eml"
    raw = _multipart(b"=?UTF-8?Q?Nota=00=1B=E2=80=AE_x?= " + b"a" * 300 + b"\r\n")
    source.write_bytes(raw)
    result = ingest_eml_path(conn, db.parent, profile_id="PF", account_id=account, path=source)
    assert result["raw_sha256"] == hashlib.sha256(raw).hexdigest()
    assert _blob(conn, db, result) == raw
    assert result["attachment_count"] == 4
    row = conn.execute("SELECT * FROM mail_messages").fetchone()
    assert row["sender_address"] == "sender@fixture.invalid"
    assert row["received_at"] == "2026-12-04T09:00:00Z"
    assert row["has_list_unsub"] == 1 and row["unsub_dkim_aligned"] == 0
    assert row["rfc_message_id"] == row["thread_key"] == _ID
    assert len(row["subject_sanitized"]) == 255
    assert row["subject_sanitized"].startswith("Nota x")
    assert all(ch not in row["subject_sanitized"] for ch in "\x00\x1b\u202e")

    parts = {r["mime_type_detected"]: r for r in conn.execute("SELECT * FROM mail_attachments")}
    assert set(parts) == {"application/pdf", "application/xml", "text/calendar", "application/zip"}
    pdf = parts["application/pdf"]
    assert (pdf["filename_sanitized"], pdf["is_encrypted_pdf"], pdf["parse_status"]) == (
        "evil.pdf",
        1,
        "LOCKED",
    )
    expected = {
        "application/pdf": _LOCKED_PDF,
        "application/xml": b'<?xml version="1.0"?>\r\n<fixture>opaque</fixture>',
        "text/calendar": b"BEGIN:VCALENDAR\r\nDESCRIPTION:inert\r\nEND:VCALENDAR",
        "application/zip": b"PK\x03\x04not-parsed-zip",
    }
    for mime, content in expected.items():
        part = parts[mime]
        if mime != "application/pdf":
            assert (part["is_encrypted_pdf"], part["parse_status"]) == (0, "PENDING")
        assert part["size_bytes"] == len(content)
        assert part["sha256"] == hashlib.sha256(content).hexdigest()
        with open_blob_stream(
            db.parent, profile_id="PF", blob_rel_path=part["blob_rel_path"]
        ) as fh:
            assert fh.read() == content
    audit = conn.execute(
        "SELECT entity_id, action, actor, details_json FROM mail_audit_events"
    ).fetchone()
    assert tuple(audit)[:3] == (result["message_pk"], "INGESTED", "system")
    assert set(
        conn.execute("SELECT DISTINCT typeof(raw_sha256) FROM mail_messages").fetchone()
    ) == {"text"}
    for suffix in ("", "-wal"):
        file = db.with_name(db.name + suffix)
        if file.exists():
            assert _BODY not in file.read_bytes()
    assert "inert" not in audit["details_json"]


def test_duplicate_levels_and_message_id_collision(bank: tuple[sqlite3.Connection, Path]) -> None:
    conn, db = bank
    pf, pj = _ensure(conn, "PF"), _ensure(conn, "PJ")
    other = ensure_mail_account(conn, profile_id="PF", email_address="other@fixture.invalid")
    first = _ingest(conn, db, pf, _multipart(), provider_id="provider-1")
    dedup = _ingest(conn, db, pf, _message(), provider_id="provider-1")
    assert dedup["message_pk"] == first["message_pk"] and dedup["deduplicated_level"] == 1
    same_raw = _ingest(conn, db, other, _multipart(), provider_id="provider-2")
    assert same_raw["message_pk"] == first["message_pk"] and same_raw["deduplicated_level"] == 2

    changed = _ingest(conn, db, pf, _multipart(b"Another subject\r\n"), provider_id="provider-3")
    assert changed["deduplicated_level"] is None
    assert changed["deduplicated_attachments"] == 4
    assert changed["message_pk"] != first["message_pk"]
    separate = _ingest(conn, db, pj, _multipart(), profile="PJ", provider_id="provider-1")
    assert separate["deduplicated_level"] is None and separate["deduplicated_attachments"] == 0
    assert separate["raw_sha256"] == first["raw_sha256"]
    assert separate["message_pk"] != first["message_pk"]
    with pytest.raises(PfoError) as err:
        _ingest(conn, db, pf, _multipart(), profile="PJ")
    assert err.value.code == "SECURITY_ERROR"
    assert err.value.details == {"code": "DLP_PROFILE_BOUNDARY"}
    pf_rows = conn.execute(
        """SELECT DISTINCT raw_sha256, rfc_message_id, thread_key, blob_rel_path
           FROM mail_messages WHERE profile_id='PF'"""
    ).fetchall()
    assert len(pf_rows) == 2
    assert all(row["rfc_message_id"] == row["thread_key"] == _ID for row in pf_rows)
    assert all(row["blob_rel_path"].startswith("blobs/PF/") for row in pf_rows)
    assert all(
        row["blob_rel_path"].startswith("blobs/" + row["profile_id"] + "/")
        for row in conn.execute("SELECT profile_id, blob_rel_path FROM mail_attachments")
    )
    assert (
        len(
            set(
                conn.execute(
                    "SELECT DISTINCT blob_rel_path FROM mail_attachments WHERE profile_id='PF'"
                ).fetchall()
            )
        )
        == 4
    )
    key = "35261212345678000190550010000001231234567890"
    conn.executemany(
        """INSERT INTO mail_extracted_docs
        (doc_id, profile_id, message_pk, doc_type, business_key, recommended_action, payload_json, created_at)
        VALUES (?, ?, ?, 'NFE_XML', ?, 'VERIFY', '{}', '2026-12-04T09:00:00Z')""",
        (
            ("invoice-1", "PF", first["message_pk"], key),
            ("invoice-2", "PF", changed["message_pk"], key),
            ("invoice-3", "PJ", separate["message_pk"], key),
        ),
    )
    assert correlate_business_key(conn, profile_id="PF", business_key=key) == (
        "invoice-1",
        "invoice-2",
    )
    assert correlate_business_key(conn, profile_id="PJ", business_key=key) == ("invoice-3",)
    assert correlate_business_key(conn, profile_id="PJ", business_key=key + "x") == ()
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM mail_audit_events WHERE action='DEDUPLICATED'"
        ).fetchone()[0]
        == 3
    )
    assert conn.execute("SELECT COUNT(*) FROM mail_extracted_docs").fetchone()[0] == 3


@pytest.mark.parametrize("encrypted", [True, False], ids=["encrypted", "plain"])
def test_pdf_with_real_trailer_and_boundary_split(
    bank: tuple[sqlite3.Connection, Path], encrypted: bool
) -> None:
    conn, db = bank
    account = _ensure(conn, "PF")
    pdf = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    if encrypted:
        writer.encrypt("fixture-only")
    writer.write(pdf)
    raw = (
        b"Content-Type: multipart/mixed; boundary=wrapped\r\n\r\n"
        b"--wrapped\r\nContent-Type: application/octet-stream\r\n\r\n"
        + pdf.getvalue()
        + b"\r\n"
        + b"x" * (CHUNK_BYTES - 1)
        + b"\r\n--wrapped--\r\n"
    )
    _ingest(conn, db, account, raw)
    part = conn.execute("SELECT * FROM mail_attachments").fetchone()
    assert (part["mime_type_detected"], part["is_encrypted_pdf"], part["parse_status"]) == (
        "application/pdf",
        int(encrypted),
        "LOCKED" if encrypted else "PENDING",
    )
    with open_blob_stream(db.parent, profile_id="PF", blob_rel_path=part["blob_rel_path"]) as blob:
        assert blob.read() == pdf.getvalue() + b"\r\n" + b"x" * (CHUNK_BYTES - 1)


def test_provider_dedup_atomic_for_concurrent_writers(
    bank: tuple[sqlite3.Connection, Path],
) -> None:
    conn, db = bank
    account = _ensure(conn, "PF")
    barrier = Barrier(2)

    def ingest(index: int) -> IngestionResult:
        class FirstRead(io.BytesIO):
            def read(self, size: int | None = -1, /) -> bytes:
                if not self.tell():
                    barrier.wait(timeout=20)
                return super().read(size)

        with closing(connect(db)) as worker:
            return ingest_raw_mime_stream(
                worker,
                db.parent,
                profile_id="PF",
                account_id=account,
                provider_msg_id="raced",
                stream=FirstRead(_message(body=f"fixture-{index}".encode("ascii"))),
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        result = list(pool.map(ingest, [1, 2]))
    assert result[0]["message_pk"] == result[1]["message_pk"]
    assert {item["deduplicated_level"] for item in result} == {None, 1}
    assert conn.execute("SELECT COUNT(*) FROM mail_messages").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM mail_audit_events").fetchone()[0] == 2
    assert not list((db.parent / "blobs").rglob(".incoming-*"))


def test_mboxrd_unescape_and_incremental_commit(bank: tuple[sqlite3.Connection, Path]) -> None:
    conn, db = bank
    account = _ensure(conn, "PF")
    first = _message(body=b"From body, not envelope\n>From quoted\n")
    second = _message(
        b"Second\r\nReferences: <root@fixture.invalid> <parent@fixture.invalid>\r\n",
        body=(b"x" * CHUNK_BYTES + _ENVELOPE + b"body after a long line\n"),
    )
    source = io.BytesIO(
        _ENVELOPE
        + first.replace(b"From body", b">From body").replace(b">From quoted", b">>From quoted")
        + _ENVELOPE
        + second
    )
    results = ingest_mbox_stream(
        conn, db.parent, profile_id="PF", account_id=account, stream=source
    )
    assert conn.execute("SELECT COUNT(*) FROM mail_messages").fetchone()[0] == 0
    assert _blob(conn, db, next(results)) == first
    assert conn.execute("SELECT COUNT(*) FROM mail_messages").fetchone()[0] == 1
    result = next(results)
    assert _blob(conn, db, result) == second
    assert (
        conn.execute(
            "SELECT thread_key FROM mail_messages WHERE message_pk=?", (result["message_pk"],)
        ).fetchone()[0]
        == "<root@fixture.invalid>"
    )
    assert list(results) == []


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (b"Subject: " + b"x" * (CHUNK_BYTES + 1) + b"\r\n\r\nbody", "Cabeçalho MIME"),
        (
            b"Content-Type: application/octet-stream\r\n"
            b"Content-Transfer-Encoding: base64\r\n\r\nnot=base64!\r\n",
            "base64 inválida",
        ),
        (
            b"Content-Type: multipart/mixed; boundary=broken\r\n\r\n"
            b"--broken\r\nContent-Type: application/pdf\r\n\r\n%PDF-1.7\r\n",
            "multipart incompleta",
        ),
    ],
    ids=["oversized-header", "invalid-base64", "unclosed-multipart"],
)
def test_malformed_mail_never_commits_partial_metadata(
    bank: tuple[sqlite3.Connection, Path], raw: bytes, message: str
) -> None:
    conn, db = bank
    account = _ensure(conn, "PF")
    with pytest.raises(PfoError, match=message) as err:
        _ingest(conn, db, account, raw)
    assert err.value.code == "VALIDATION_ERROR"
    for table in ("mail_messages", "mail_attachments", "mail_audit_events"):
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    assert not list((db.parent / "blobs").rglob(".incoming-*"))


def test_tc041_ingests_over_500_mib_with_bounded_memory(
    bank: tuple[sqlite3.Connection, Path],
) -> None:
    conn, db = bank
    with TemporaryDirectory(dir=db.parent) as directory:
        _run_streaming_benchmark(conn, db, Path(directory))


def _run_streaming_benchmark(conn: sqlite3.Connection, db: Path, base: Path) -> None:
    account = _ensure(conn, "PF")
    source = base / "large.mbox"
    block = b"x" * (1024 * 1024 - 1) + b"\n"
    messages = 12
    blocks_per_message = 43
    try:
        with source.open("wb") as out:
            for value in range(messages):
                out.write(_ENVELOPE)
                out.write(_message(body=f"fixture-{value}\n".encode("ascii")))
                for _ in range(blocks_per_message):
                    out.write(block)
        source_size = source.stat().st_size
        assert source_size > 500 * 1024 * 1024
        tracemalloc.start()
        try:
            with closing(
                ingest_mbox_path(conn, base, profile_id="PF", account_id=account, path=source)
            ) as results:
                count = sum(item["deduplicated_level"] is None for item in results)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert count == messages
        assert peak < 64 * 1024 * 1024
        rows = conn.execute("SELECT blob_rel_path FROM mail_messages").fetchall()
        assert len(rows) == messages
        assert sum((base / row[0]).stat().st_size for row in rows) == (
            source_size - messages * len(_ENVELOPE)
        )
        assert sum(path.stat().st_size for path in db.parent.glob("pfo.db*")) < 5 * 1024 * 1024
        assert not list((base / "blobs").rglob(".incoming-*"))
        print(f"TC-041 mbox_bytes={source_size} peak_traced_bytes={peak} messages={count}")
    finally:
        source.unlink(missing_ok=True)
    assert not source.exists()
