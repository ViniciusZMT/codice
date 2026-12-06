"""T-050: preserve both documents and unlock only through local, in-memory input."""

from __future__ import annotations

import getpass
import io
import json
import os
import sqlite3
import warnings
from collections.abc import Callable, Iterator
from contextlib import closing
from email.message import EmailMessage
from email.policy import SMTP
from pathlib import Path
from types import SimpleNamespace
from typing import BinaryIO

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from pfo.core.audit import new_id
from pfo.core.contexts import init_system
from pfo.core.errors import PfoError
from pfo.mail_guard import (
    compute_nfe_access_key_dv,
    detect_and_record_conflicts,
    ensure_mail_account,
    ingest_raw_mime_stream,
    list_doc_conflicts,
    resolve_doc_conflict,
    unlock_pdf_attachment,
)
from pfo.mail_guard.blob_store import read_blob_path
from pfo.mail_guard.extractors import AttachmentExtraction, extract_and_persist_attachment_docs
from pfo.mail_guard.pdf_unlock import _read_into
from pfo.mail_guard.sandbox_worker import _env
from pfo.storage.db import connect
from pfo.storage.migrator import apply_migrations

_ISSUER = "12ABC34501DE35"
_RECIPIENT = "11222333000181"
# Synthetic check-digit fixture only, not a real payable instrument.
_BARCODE = "00195168000001234560000000000000000000000001"
_FIXTURE_PASSWORD = b"local-test-only:violet-sky-929"
_FIXTURE_WRONG = b"local-test-only:ocean-blue-383"
_FISCAL_BASE = "352612" + _ISSUER + "55007000000042101234567"
_FISCAL_KEY = _FISCAL_BASE + compute_nfe_access_key_dv(_FISCAL_BASE)


@pytest.fixture
def store(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, Path]]:
    base = tmp_path / "mail"
    with closing(connect(base / "pfo.db")) as conn:
        apply_migrations(conn)
        init_system(conn, contexts=["PF", "PJ"])
        yield conn, base


def _message_attachment(
    store: tuple[sqlite3.Connection, Path],
    *,
    payload: bytes,
    number: int,
    mime: str,
    filename: str,
    profile_id: str = "PF",
) -> tuple[str, str]:
    conn, base = store
    account = ensure_mail_account(
        conn, profile_id=profile_id, email_address="owner@example.invalid"
    )
    mail = EmailMessage(policy=SMTP)
    mail["From"] = "billing@example.invalid"
    mail["Date"] = "Fri, 4 Dec 2026 10:00:00 -0300"
    mail["Subject"] = f"Fixture {number}"
    major, minor = mime.split("/")
    mail.add_attachment(payload, maintype=major, subtype=minor, filename=filename)
    msg = ingest_raw_mime_stream(
        conn,
        base,
        profile_id=profile_id,
        account_id=account,
        stream=io.BytesIO(mail.as_bytes()),
    )["message_pk"]
    attachment = conn.execute(
        "SELECT attachment_pk FROM mail_attachments WHERE message_pk=? AND profile_id=?",
        (msg, profile_id),
    ).fetchone()[0]
    return msg, attachment


def _extract(
    store: tuple[sqlite3.Connection, Path],
    source: tuple[str, str],
    *,
    profile_id: str = "PF",
) -> AttachmentExtraction:
    conn, base = store
    return extract_and_persist_attachment_docs(
        conn, base, profile_id=profile_id, message_pk=source[0], attachment_pk=source[1]
    )


def _nfe(amount: str, due: str) -> bytes:
    return (
        f'<NFe xmlns="http://www.portalfiscal.inf.br/nfe"><infNFe Id="NFe{_FISCAL_KEY}">'
        f"<ide><dEmi>2026-12-04</dEmi></ide><emit><CNPJ>{_ISSUER}</CNPJ></emit>"
        f"<dest><CNPJ>{_RECIPIENT}</CNPJ></dest>"
        f"<total><ICMSTot><vNF>{amount}</vNF></ICMSTot></total>"
        f"<cobr><dup><dVenc>{due}</dVenc></dup></cobr></infNFe></NFe>"
    ).encode()


def _blob(conn: sqlite3.Connection, base: Path, attachment: str, profile: str = "PF") -> Path:
    reference = conn.execute(
        "SELECT blob_rel_path FROM mail_attachments WHERE attachment_pk=? AND profile_id=?",
        (attachment, profile),
    ).fetchone()[0]
    return read_blob_path(base, profile_id=profile, blob_rel_path=reference)


def test_tc050b_conflicting_alpha_nfe_preserves_documents_and_blobs(
    store: tuple[sqlite3.Connection, Path],
) -> None:
    conn, base = store
    original = _nfe("210.01", "2026-12-20")
    incoming = _nfe("214.05", "2026-12-22")
    sources = [
        _message_attachment(
            store, payload=data, number=i, mime="application/xml", filename="nota.xml"
        )
        for i, data in enumerate((original, incoming))
    ]
    first = _extract(store, sources[0])
    second = _extract(store, sources[1])
    assert first["opened_conflict_ids"] == ()
    [conflict_id] = second["opened_conflict_ids"]
    [same_first] = first["documents"]
    [same_second] = second["documents"]
    assert same_second["existing_business_key_doc_ids"] == (same_first["doc_id"],)
    [conflict] = list_doc_conflicts(
        conn, profile_id="PF", status="OPEN", business_key=f"nfe:{_FISCAL_KEY}"
    )
    assert conflict["conflict_id"] == conflict_id
    assert conflict["existing_doc_id"] == same_first["doc_id"]
    assert conflict["incoming_doc_id"] == same_second["doc_id"]
    assert conflict["diff_summary"] == {
        "amount_cents": {"existing": 21001, "incoming": 21405},
        "due_date": {"existing": "2026-12-20", "incoming": "2026-12-22"},
    }
    row = conn.execute(
        "SELECT diff_summary_json FROM mail_doc_conflicts WHERE conflict_id=?", (conflict_id,)
    ).fetchone()
    assert json.loads(row[0]) == conflict["diff_summary"]
    assert (
        conn.execute("SELECT count(*) FROM mail_extracted_docs WHERE profile_id='PF'").fetchone()[0]
        == 2
    )
    assert [_blob(conn, base, att).read_bytes() for _, att in sources] == [original, incoming]
    audit = conn.execute(
        "SELECT details_json FROM mail_audit_events WHERE entity_id=? AND action='DOC_CONFLICT_OPENED'",
        (conflict_id,),
    ).fetchone()[0]
    assert json.loads(audit)["changed_fields"] == ["amount_cents", "due_date"]
    assert _FISCAL_KEY not in audit and "<NFe" not in audit
    assert _extract(store, sources[1])["opened_conflict_ids"] == ()
    assert list_doc_conflicts(conn, profile_id="PF", message_pk=sources[0][0]) == [conflict]
    assert list_doc_conflicts(conn, profile_id="PF", message_pk=sources[1][0]) == [conflict]


def test_equivalent_documents_and_cross_profile_do_not_open_conflicts(
    store: tuple[sqlite3.Connection, Path],
) -> None:
    conn, _ = store
    xml = _nfe("210.01", "2026-12-20")
    for i, (profile, source) in enumerate(
        (
            ("PF", xml),
            ("PF", b"<!-- different evidence bytes -->" + xml),
            ("PJ", _nfe("211.01", "2026-12-22")),
        )
    ):
        refs = _message_attachment(
            store,
            payload=source,
            number=i,
            mime="application/xml",
            filename="nota.xml",
            profile_id=profile,
        )
        assert _extract(store, refs, profile_id=profile)["opened_conflict_ids"] == ()
    assert (
        list_doc_conflicts(conn, profile_id="PF") == list_doc_conflicts(conn, profile_id="PJ") == []
    )
    assert conn.execute("SELECT count(*) FROM mail_extracted_docs").fetchone()[0] == 3


def _pix_pair(store: tuple[sqlite3.Connection, Path]) -> tuple[str, str]:
    conn, _ = store
    message, _ = _message_attachment(
        store, payload=b"fixture", number=11, mime="text/plain", filename="fixture.txt"
    )
    documents: list[str] = []
    for key in ("first@example.invalid", "second@example.invalid"):
        identifier = new_id("mdoc")
        conn.execute(
            """INSERT INTO mail_extracted_docs(doc_id, profile_id, message_pk, doc_type, business_key,
                amount_cents, recommended_action, payload_json, created_at)
            VALUES (?, 'PF', ?, 'PIX_BRCODE', 'pix:TEST', 99, 'verify-payment-instrument', ?, ?)""",
            (identifier, message, json.dumps({"pix_key": key}), "2026-12-04T00:00:00Z"),
        )
        documents.append(identifier)
    return documents[0], documents[1]


@pytest.mark.parametrize(
    "resolution", ["RESOLVED_KEEP_EXISTING", "RESOLVED_KEEP_INCOMING", "DISMISSED"]
)
def test_only_human_resolves_open_conflict_and_preserves_sources(
    store: tuple[sqlite3.Connection, Path], resolution: str
) -> None:
    conn, _ = store
    existing, incoming = _pix_pair(store)
    documents = [
        tuple(row) for row in conn.execute("SELECT * FROM mail_extracted_docs ORDER BY rowid")
    ]
    [conflict] = detect_and_record_conflicts(conn, profile_id="PF", incoming_doc_id=incoming)
    [view] = list_doc_conflicts(conn, profile_id="PF")
    assert view["diff_summary"] == {
        "payload.pix_key": {
            "existing": "first@example.invalid",
            "incoming": "second@example.invalid",
        }
    }
    assert detect_and_record_conflicts(conn, profile_id="PF", incoming_doc_id=existing) == ()
    assert list_doc_conflicts(conn, profile_id="PJ") == []
    for actor in ("agent", "system"):
        with pytest.raises(PfoError) as error:
            resolve_doc_conflict(
                conn, profile_id="PF", conflict_id=conflict, resolution=resolution, actor=actor
            )
        assert error.value.code == "SECURITY_ERROR"
        assert error.value.details["code"] == "DOC_CONFLICT_RESOLUTION_BLOCKED"
    with pytest.raises(PfoError) as error:
        resolve_doc_conflict(conn, profile_id="PJ", conflict_id=conflict, resolution=resolution)
    assert error.value.details["code"] == "DLP_PROFILE_BOUNDARY"
    [open_conflict] = list_doc_conflicts(conn, profile_id="PF", status="OPEN")
    assert open_conflict["conflict_id"] == conflict
    resolved = resolve_doc_conflict(
        conn, profile_id="PF", conflict_id=conflict, resolution=resolution, resolved_by="reviewer"
    )
    assert (resolved["status"], resolved["resolved_by"]) == (resolution, "reviewer")
    assert resolved["resolved_at"]
    with pytest.raises(PfoError, match="abertos"):
        resolve_doc_conflict(
            conn, profile_id="PF", conflict_id=conflict, resolution="RESOLVED_KEEP_INCOMING"
        )
    assert detect_and_record_conflicts(conn, profile_id="PF", incoming_doc_id=incoming) == ()
    assert list_doc_conflicts(conn, profile_id="PF", status=resolution) == [resolved]
    assert [
        tuple(row) for row in conn.execute("SELECT * FROM mail_extracted_docs ORDER BY rowid")
    ] == documents
    assert (
        conn.execute(
            "SELECT count(*) FROM mail_audit_events WHERE action='DOC_CONFLICT_RESOLUTION_BLOCKED'"
        ).fetchone()[0]
        == 2
    )
    assert (
        conn.execute(
            "SELECT count(*) FROM mail_audit_events WHERE action='DOC_CONFLICT_RESOLVED' AND entity_id=?",
            (conflict,),
        ).fetchone()[0]
        == 1
    )


def _encrypted_boleto() -> bytes:
    with PdfWriter() as writer:
        page = writer.add_blank_page(width=700, height=400)
        page[NameObject("/Resources")] = DictionaryObject(
            {
                NameObject("/Font"): DictionaryObject(
                    {
                        NameObject("/F1"): DictionaryObject(
                            {
                                NameObject("/Type"): NameObject("/Font"),
                                NameObject("/Subtype"): NameObject("/Type1"),
                                NameObject("/BaseFont"): NameObject("/Helvetica"),
                            }
                        )
                    }
                )
            }
        )
        stream = DecodedStreamObject()
        stream.set_data(
            f"BT /F1 12 Tf 20 350 Td ({_BARCODE}) Tj 0 -20 Td "
            f"(Cedente CNPJ: {_RECIPIENT}) Tj ET".encode()
        )
        page.replace_contents(stream)
        writer.encrypt(_FIXTURE_PASSWORD.decode(), algorithm="AES-256")
        out = io.BytesIO()
        writer.write(out)
        return out.getvalue()


def _status(conn: sqlite3.Connection, attachment_pk: str) -> str:
    return conn.execute(
        "SELECT parse_status FROM mail_attachments WHERE attachment_pk=?", (attachment_pk,)
    ).fetchone()[0]


def _snapshot(root: Path) -> set[Path]:
    return {path.relative_to(root) for path in root.rglob("*")}


def test_tc050b_pdf_unlock_and_boleto_conflict_are_memory_only(
    store: tuple[sqlite3.Connection, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, base = store
    scratch = base.parent / "worker-temp"
    scratch.mkdir()
    env = _env()
    monkeypatch.setattr(
        "pfo.mail_guard.sandbox_worker._env",
        lambda: {**env, "TMP": str(scratch), "TEMP": str(scratch), "TMPDIR": str(scratch)},
    )
    original = _message_attachment(
        store,
        payload=f"{_BARCODE}\nCedente CNPJ: {_ISSUER}\n".encode(),
        number=13,
        mime="text/plain",
        filename="boleto.txt",
    )
    [prior_doc] = _extract(store, original)["documents"]
    encrypted = _encrypted_boleto()
    source = _message_attachment(
        store, payload=encrypted, number=14, mime="application/pdf", filename="boleto.pdf"
    )
    _, attachment = source
    blob = _blob(conn, base, attachment)
    assert PdfReader(io.BytesIO(blob.read_bytes())).is_encrypted
    assert _status(conn, attachment) == "LOCKED"
    before_assets, before_temp = _snapshot(base), _snapshot(scratch)

    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb") as reader:
        with os.fdopen(write_fd, "wb") as writer:
            writer.write(_FIXTURE_WRONG + b"\n")
        wrong = unlock_pdf_attachment(
            conn, base, profile_id="PF", attachment_pk=attachment, password_stream=reader
        )
    assert wrong == {"parse_status": "LOCKED", "documents": [], "opened_conflict_ids": ()}
    assert _status(conn, attachment) == "LOCKED"
    result = unlock_pdf_attachment(
        conn,
        base,
        profile_id="PF",
        attachment_pk=attachment,
        password_stream=io.BytesIO(_FIXTURE_PASSWORD + b"\r\n"),
    )
    assert result["parse_status"] == _status(conn, attachment) == "PARSED"
    [doc] = result["documents"]
    assert doc["doc_type"] == "BOLETO"
    assert doc["business_key"] == "boleto:" + _BARCODE
    assert doc["beneficiary_cnpj"] == _RECIPIENT
    [conflict_id] = result["opened_conflict_ids"]
    [view] = list_doc_conflicts(conn, profile_id="PF", status="OPEN")
    assert view["conflict_id"] == conflict_id
    assert view["existing_doc_id"] == prior_doc["doc_id"]
    assert view["diff_summary"] == {
        "beneficiary_cnpj": {"existing": _ISSUER, "incoming": _RECIPIENT}
    }
    assert blob.read_bytes() == encrypted
    assert _snapshot(base) == before_assets and _snapshot(scratch) == before_temp
    assert PdfReader(io.BytesIO(blob.read_bytes())).is_encrypted
    actions = [
        row[0]
        for row in conn.execute(
            "SELECT action FROM mail_audit_events WHERE entity_id=? AND action LIKE 'PDF_UNLOCK_%' ORDER BY rowid",
            (attachment,),
        )
    ]
    assert actions == ["PDF_UNLOCK_FAILED", "PDF_UNLOCK_SUCCEEDED"]
    persisted_files = [
        file
        for file in base.rglob("*")
        if file.is_file() and file.name != "pfo.db.maintenance.lock"
    ]
    for secret in (_FIXTURE_PASSWORD, _FIXTURE_WRONG):
        assert secret.decode() not in repr((wrong, result))
        assert all(secret not in file.read_bytes() for file in persisted_files)


class _MustNotRead(io.BytesIO):
    def readline(self, size: int = -1) -> bytes:
        raise AssertionError("Unauthorized call read secret input")


@pytest.mark.parametrize(
    ("channel", "actor", "profile", "expected"),
    [
        ("mcp", "human", "PF", "UNLOCK_PDF_MCP_BLOCKED"),
        ("local_cli", "agent", "PF", "UNLOCK_PDF_MCP_BLOCKED"),
        ("local_cli", "human", "PJ", "DLP_PROFILE_BOUNDARY"),
    ],
)
def test_unlock_policy_is_checked_before_input(
    store: tuple[sqlite3.Connection, Path], channel: str, actor: str, profile: str, expected: str
) -> None:
    conn, base = store
    _, attachment = _message_attachment(
        store, payload=_encrypted_boleto(), number=21, mime="application/pdf", filename="boleto.pdf"
    )
    with pytest.raises(PfoError) as error:
        unlock_pdf_attachment(
            conn,
            base,
            profile_id=profile,
            attachment_pk=attachment,
            password_stream=_MustNotRead(),
            channel=channel,
            actor=actor,
        )
    assert error.value.code == "SECURITY_ERROR" and error.value.details["code"] == expected
    assert _status(conn, attachment) == "LOCKED"
    denied = conn.execute(
        "SELECT details_json FROM mail_audit_events WHERE action='PDF_UNLOCK_BLOCKED'"
    ).fetchall()
    assert len(denied) == int(expected == "UNLOCK_PDF_MCP_BLOCKED")


def test_secret_input_rejects_regular_files_and_echo_fallback(
    store: tuple[sqlite3.Connection, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, base = store
    _, attachment = _message_attachment(
        store, payload=_encrypted_boleto(), number=23, mime="application/pdf", filename="boleto.pdf"
    )
    # Only ordinary synthetic bytes are put in this file. The password API must not read it.
    local_file = base.parent / "not-stdin.txt"
    local_file.write_bytes(b"not-a-password")

    def would_echo(_: str) -> str:
        warnings.warn("Terminal would echo fixture text", getpass.GetPassWarning, stacklevel=2)
        raise AssertionError("The warning must abort before password entry")

    monkeypatch.setattr("pfo.mail_guard.pdf_unlock.sys.stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr("pfo.mail_guard.pdf_unlock.getpass.getpass", would_echo)
    with local_file.open("rb") as stream:
        with pytest.raises(PfoError) as blocked:
            unlock_pdf_attachment(
                conn, base, profile_id="PF", attachment_pk=attachment, password_stream=stream
            )
        assert stream.tell() == 0 and blocked.value.details["code"] == "PDF_PASSWORD_INPUT_INVALID"
    with pytest.raises(PfoError) as error:
        unlock_pdf_attachment(conn, base, profile_id="PF", attachment_pk=attachment)
    assert error.value.details["code"] == "PDF_PASSWORD_INPUT_INVALID"
    assert _status(conn, attachment) == "LOCKED"


def test_password_buffer_is_wiped_even_when_worker_call_fails(
    store: tuple[sqlite3.Connection, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, base = store
    _, attachment = _message_attachment(
        store, payload=_encrypted_boleto(), number=24, mime="application/pdf", filename="boleto.pdf"
    )
    observed: list[bytearray] = []

    def capture_buffer(
        buffer: bytearray, stream: BinaryIO | None, prompt: Callable[[str], str] | None
    ) -> None:
        _read_into(buffer, stream, prompt)
        observed.append(buffer)

    def unavailable(*args: object, **kwargs: object) -> None:
        assert conn.in_transaction
        raise PfoError("INTEGRITY_ERROR", "Falha de teste no worker.")

    def prompt_without_echo(_: str) -> str:
        assert not conn.in_transaction
        return _FIXTURE_PASSWORD.decode()

    monkeypatch.setattr("pfo.mail_guard.pdf_unlock._read_into", capture_buffer)
    monkeypatch.setattr("pfo.mail_guard.pdf_unlock.parse_attachment_in_sandbox", unavailable)
    with pytest.raises(PfoError, match="Falha de teste no worker") as error:
        unlock_pdf_attachment(
            conn,
            base,
            profile_id="PF",
            attachment_pk=attachment,
            prompt_no_echo=prompt_without_echo,
        )
    assert _FIXTURE_PASSWORD.decode() not in str(error.value)
    assert observed == [bytearray(len(_FIXTURE_PASSWORD))]
    assert _status(conn, attachment) == "LOCKED"


def test_conflict_audit_failure_rolls_back_incoming_doc(
    store: tuple[sqlite3.Connection, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, _ = store
    earlier = _message_attachment(
        store,
        payload=_nfe("10.01", "2026-12-20"),
        number=31,
        mime="application/xml",
        filename="nota.xml",
    )
    newer = _message_attachment(
        store,
        payload=_nfe("10.99", "2026-12-20"),
        number=32,
        mime="application/xml",
        filename="nota.xml",
    )
    [prior] = _extract(store, earlier)["documents"]

    def fail_audit(*args: object, **kwargs: object) -> str:
        raise PfoError("INTEGRITY_ERROR", "Falha de teste na trilha de auditoria.")

    monkeypatch.setattr("pfo.mail_guard.conflicts.record_mail_audit", fail_audit)
    with pytest.raises(PfoError, match="Falha de teste"):
        _extract(store, newer)
    assert list_doc_conflicts(conn, profile_id="PF") == []
    assert [row[0] for row in conn.execute("SELECT doc_id FROM mail_extracted_docs")] == [
        prior["doc_id"]
    ]
