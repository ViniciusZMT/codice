"""Defensive T-046 fixtures. No real secrets, external services, or active payloads."""

from __future__ import annotations

import base64
import io
import sqlite3
import subprocess
import zipfile
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from time import monotonic_ns

import pytest
from pypdf import PdfWriter
from pypdf.actions import JavaScript
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from pfo.core.contexts import init_system
from pfo.core.errors import PfoError
from pfo.mail_guard import ensure_mail_account, ingest_raw_mime_stream, sandbox_worker
from pfo.mail_guard.blob_store import write_blob_bytes
from pfo.mail_guard.sandbox_worker import (
    MAX_UNCOMPRESSED_BYTES,
    parse_attachment_in_sandbox,
    run_sandbox_parse_blob,
    run_sandbox_parse_bytes,
)
from pfo.storage.db import connect
from pfo.storage.migrator import apply_migrations

_ICS = (
    b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nMETHOD:REQUEST\r\n"
    b"BEGIN:VEVENT\r\nUID:fixture-1\r\nDTSTART:20261204T091500Z\r\n"
    b'DTEND:20261204T093000Z\r\nORGANIZER;CN="Agenda: Fixture":mailto:agenda@fixture.invalid\r\n'
    b"SUMMARY:Evento externo\r\nLOCATION:Local de teste\r\n"
    b"DESCRIPTION:Texto externo inerte.\\nEsta descri\xc3\xa7\xc3\xa3o\r\n"
    b"  n\xc3\xa3o autoriza a\xc3\xa7\xc3\xb5es.\r\n"
    b"BEGIN:VALARM\r\nACTION:DISPLAY\r\nDESCRIPTION:Alarme externo inerte\r\nEND:VALARM\r\n"
    b"END:VEVENT\r\nEND:VCALENDAR\r\n"
)


@pytest.fixture
def bank(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, Path]]:
    with closing(connect(tmp_path / "pfo.db")) as conn:
        apply_migrations(conn)
        init_system(conn, contexts=["PF", "PJ"])
        yield conn, tmp_path


def _zip(items: dict[str, bytes], compression: int = zipfile.ZIP_STORED) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression) as archive:
        for name, payload in items.items():
            archive.writestr(name, payload)
    return out.getvalue()


def _pdf(password: bytes | None = None, *, active: bool = False) -> bytes:
    writer = PdfWriter()
    page = writer.add_blank_page(width=300, height=400)
    helvetica = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): helvetica}),
        }
    )
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 16 Tf 30 40 Td (Amostra PDF local) Tj ET")
    page.replace_contents(stream)
    if active:
        writer.add_open_action(JavaScript(""))  # Empty action, no executable payload.
    if password is not None:
        writer.encrypt(password.decode("ascii"), algorithm="AES-256")
    result = io.BytesIO()
    writer.write(result)
    return result.getvalue()


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16", "utf-32"])
def test_tc044_xml_rejects_dtd_before_parsing(encoding: str) -> None:
    # An empty declaration exercises the default-deny guard without an XXE payload.
    raw = "<!DOCTYPE fixture><fixture>amostra</fixture>".encode(encoding)
    result = run_sandbox_parse_bytes(raw, mime_type="application/xml")
    assert result["parse_status"] == "SANDBOX_REJECTED"
    assert result["reason"] == "XML_DTD_XXE_BLOCKED"
    assert result["data"] == {}


def test_xml_structure_and_external_schema_reference_policy() -> None:
    legal = (
        b'<NFe xmlns="urn:nfe"><infNFe Id="NFe123"><xNome>Teste &amp; Cia</xNome></infNFe></NFe>'
    )
    result = run_sandbox_parse_bytes(
        legal, mime_type="application/octet-stream", filename="nota.xml"
    )
    assert result["parse_status"] == "PARSED"
    root = result["data"]["root"]
    assert isinstance(root, dict)
    assert root["tag"] == "urn:nfe}NFe"
    children = root["children"]
    assert isinstance(children, list)
    assert "Teste & Cia" in str(children)

    external = (
        b'<fixture xmlns:s="http://www.w3.org/2001/XMLSchema-instance" '
        b's:noNamespaceSchemaLocation="urn:fixture-schema"/>'
    )
    denied = run_sandbox_parse_bytes(external, mime_type="text/xml")
    assert denied["reason"] == "XML_DTD_XXE_BLOCKED"
    too_deep = run_sandbox_parse_bytes(b"<r>" * 33 + b"</r>" * 33, mime_type="text/xml")
    assert too_deep["reason"] == "XML_STRUCTURE_LIMIT"


def test_tc044_zip_expansion_policy_uses_bounded_benign_fixtures() -> None:
    ordinary = _zip({"fixture.txt": b"fixture-text " * 6}, zipfile.ZIP_DEFLATED)
    ok = run_sandbox_parse_bytes(ordinary, mime_type="application/zip")
    assert ok["parse_status"] == "PARSED"
    rejected = run_sandbox_parse_bytes(ordinary, mime_type="application/zip", max_expansion_ratio=2)
    assert rejected["reason"] == "ZIP_EXPANSION_LIMIT"
    assert rejected["data"] == {}

    # Unit-test the absolute metadata guard with a synthetic record, not a large
    # or high-expansion archive. The decoder must never open the entry.
    result = sandbox_worker._limits(10, sandbox_worker.MAX_RAM_BYTES, 20, MAX_UNCOMPRESSED_BYTES)
    with pytest.MonkeyPatch.context() as patch:
        match = zipfile.ZipInfo("fixture.txt")
        match.file_size = MAX_UNCOMPRESSED_BYTES + 1

        def list_stub(_: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
            return [match]

        patch.setattr(zipfile.ZipFile, "infolist", list_stub)
        capped = sandbox_worker._parse(ordinary, "application/zip", None, result)
    assert capped["reason"] == "ZIP_EXPANSION_LIMIT"


def test_tc044_zip_rejects_unsafe_paths_and_nested_archives() -> None:
    dotted_name = _zip({"fixture/./note.txt": b"amostra"})
    assert (
        run_sandbox_parse_bytes(dotted_name, mime_type="application/zip")["reason"]
        == "ZIP_UNSAFE_PATH"
    )
    nested = _zip({"container.bin": _zip({"note.txt": b"amostra"})})
    assert (
        run_sandbox_parse_bytes(nested, mime_type="application/zip")["reason"]
        == "ZIP_NESTED_ARCHIVE"
    )


def test_zip_safely_inspects_only_supported_entries() -> None:
    raw = _zip({"a/nota.xml": b"<fixture>XML</fixture>", "b/ficha.ics": _ICS, "blob.bin": b"\x00"})
    result = run_sandbox_parse_bytes(raw, mime_type="application/octet-stream")
    assert result["parse_status"] == "PARSED"
    entries = result["data"]["entries"]
    assert isinstance(entries, list)
    assert [entry["parse_status"] for entry in entries if isinstance(entry, dict)] == [
        "PARSED",
        "PARSED",
        "UNSUPPORTED",
    ]
    assert "inert_only" in str(entries)


def test_pdf_active_marker_is_only_an_alert() -> None:
    result = run_sandbox_parse_bytes(_pdf(active=True), mime_type="application/pdf")
    assert result["parse_status"] == "PARSED"
    assert result["data"]["text"] == "Amostra PDF local"
    assert result["data"]["active_content_detected"] is True


def test_pdf_password_only_on_stdin_no_decrypted_file(tmp_path: Path) -> None:
    password = b"fixture-only-password"
    raw = _pdf(password)
    blob = write_blob_bytes(tmp_path, profile_id="PF", data=raw)
    files_before = {path.relative_to(tmp_path) for path in tmp_path.rglob("*")}
    common = {
        "profile_id": "PF",
        "blob_rel_path": blob["blob_rel_path"],
        "mime_type": "application/pdf",
    }
    locked = run_sandbox_parse_blob(tmp_path, **common)
    assert (locked["parse_status"], locked["reason"]) == ("LOCKED", "PDF_ENCRYPTED_LOCKED")
    wrong = run_sandbox_parse_blob(tmp_path, **common, pdf_password=b"fixture-invalid")
    assert (wrong["parse_status"], wrong["reason"]) == ("LOCKED", "PDF_WRONG_PASSWORD")
    unlocked = run_sandbox_parse_blob(tmp_path, **common, pdf_password=password)
    assert unlocked["parse_status"] == "PARSED"
    assert unlocked["data"]["text"] == "Amostra PDF local"
    assert password.decode() not in str(unlocked)
    assert {path.relative_to(tmp_path) for path in tmp_path.rglob("*")} == files_before


def test_html_returns_plain_text_and_only_safe_link_domains() -> None:
    html = (
        b'<body onload=""><script>texto suprimido</script><style>estilo</style>'
        b'<iframe>quadro</iframe><object>objeto</object><embed src="about:blank">'
        b'<p>Vis\xc3\xadvel <a href="https://fixture.invalid/p?a=b">nota</a> '
        b'<a href="mailto:owner@fixture.invalid">email</a></p></body>'
    )
    result = run_sandbox_parse_bytes(html, mime_type="text/html; charset=utf-8")
    assert result["parse_status"] == "PARSED"
    assert result["data"] == {"text": "Visível nota email", "link_domains": ["fixture.invalid"]}


def _child_harness(snippet: str) -> tuple[str, ...]:
    command = sandbox_worker._worker_command()
    # Preserve the same launcher, curated paths, Job and pipes as production.
    bootstrap = command[-1].split("from pfo.mail_guard.sandbox_worker import main", 1)[0]
    return (*command[:-1], bootstrap + "\n" + snippet)


def test_actual_child_has_no_inherited_secrets_network_or_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PFO_TEST_CREDENTIAL", "synthetic-parent-only")
    monkeypatch.setenv("PFO_DB_PATH", "synthetic-path-not-a-database")
    command = _child_harness("""
import json, os, socket, sqlite3, sys, urllib.request, http.client
from pfo.mail_guard.sandbox_worker import _check_worker_job, _lock_down, _limits, _posix_limits
limits = _limits(10, 256 * 1024 * 1024, 20, 50 * 1024 * 1024)
_posix_limits(limits)
_check_worker_job(limits)
_lock_down()
sys.stdin.buffer.read()
def blocked(fn):
    try:
        fn()
    except PermissionError as exc:
        return str(exc)
    return "allowed"
blocked_calls = [
    blocked(socket.socket),
    blocked(lambda: socket.getaddrinfo("localhost", None)),
    blocked(lambda: urllib.request.urlopen("about:blank")),
    blocked(lambda: http.client.HTTPConnection("localhost")),
    blocked(lambda: sqlite3.connect(":memory:")),
    blocked(lambda: open(os.devnull, "rb")),
]
data = {"blocked": blocked_calls, "has_credential": "PFO_TEST_CREDENTIAL" in os.environ,
        "has_db_path": "PFO_DB_PATH" in os.environ}
sys.stdout.write(json.dumps({"parse_status":"PARSED","reason":None,"mime_type":"text/plain","data":data}))
""")
    monkeypatch.setattr(sandbox_worker, "_worker_command", lambda: command)
    result = run_sandbox_parse_bytes(b"proof", mime_type="text/plain")
    assert result["data"] == {
        "blocked": ["SANDBOX_NETWORK_BLOCKED"] * 4 + ["SANDBOX_IO_BLOCKED"] * 2,
        "has_credential": False,
        "has_db_path": False,
    }


def test_actual_timeout_terminates_and_reaps_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    command = _child_harness("import time; time.sleep(60)")
    processes: list[subprocess.Popen[bytes]] = []
    popen = subprocess.Popen

    def spawn(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        proc = popen(*args, **kwargs)
        processes.append(proc)
        return proc

    monkeypatch.setattr(sandbox_worker, "_worker_command", lambda: command)
    monkeypatch.setattr(subprocess, "Popen", spawn)
    before = monotonic_ns()
    result = run_sandbox_parse_bytes(b"sample", mime_type="text/plain", timeout_seconds=1)
    assert monotonic_ns() - before < 10_000_000_000
    assert result["reason"] == "SANDBOX_TIMEOUT"
    assert len(processes) == 1 and processes[0].poll() is not None


def test_tc044_ics_ingestion_is_inert_and_audited(
    bank: tuple[sqlite3.Connection, Path],
) -> None:
    conn, base = bank
    account = ensure_mail_account(conn, profile_id="PF", email_address="owner@fixture.invalid")
    mime = (
        b"From: fixture@fixture.invalid\r\nSubject: agenda\r\n"
        b"Content-Type: text/calendar\r\nContent-Disposition: attachment; filename=fixture.ics\r\n"
        b"Content-Transfer-Encoding: base64\r\n\r\n" + base64.encodebytes(_ICS)
    )
    ingest_raw_mime_stream(conn, base, profile_id="PF", account_id=account, stream=io.BytesIO(mime))
    row = conn.execute("SELECT attachment_pk, parse_status FROM mail_attachments").fetchone()
    attachment = row["attachment_pk"]
    assert row["parse_status"] == "PENDING"
    count = conn.execute("SELECT COUNT(*) FROM calendar_events").fetchone()[0]
    with pytest.raises(PfoError) as denied:
        parse_attachment_in_sandbox(conn, base, profile_id="PJ", attachment_pk=attachment)
    assert denied.value.details == {"code": "DLP_PROFILE_BOUNDARY"}
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM mail_audit_events WHERE action='SANDBOX_PARSE'"
        ).fetchone()[0]
        == 0
    )
    result = parse_attachment_in_sandbox(conn, base, profile_id="PF", attachment_pk=attachment)
    assert result["parse_status"] == "PARSED"
    assert result["data"]["inert_only"] is True
    assert result["data"]["method"] == "REQUEST"
    events = result["data"]["events"]
    assert isinstance(events, list) and isinstance(events[0], dict)
    assert events[0]["summary"] == "Evento externo"
    assert events[0]["dtstart"] == "20261204T091500Z"
    assert events[0]["uid"] == "fixture-1"
    assert events[0]["organizer"] == "mailto:agenda@fixture.invalid"
    assert events[0]["method"] == "REQUEST"
    assert "Alarme externo" not in str(events)
    assert "não autoriza ações." in str(events[0]["description_sanitized"])
    assert conn.execute("SELECT COUNT(*) FROM calendar_events").fetchone()[0] == count == 0
    assert conn.execute("SELECT parse_status FROM mail_attachments").fetchone()[0] == "PARSED"
    audit = conn.execute(
        "SELECT details_json FROM mail_audit_events WHERE action='SANDBOX_PARSE'"
    ).fetchone()[0]
    assert "PARSED" in audit and "Texto externo" not in audit


def test_unknown_mime_and_limit_arguments_fail_cleanly() -> None:
    assert (
        run_sandbox_parse_bytes(b"opaque", mime_type="application/octet-stream")["parse_status"]
        == "UNSUPPORTED"
    )
    with pytest.raises(PfoError) as invalid:
        run_sandbox_parse_bytes(b"opaque", mime_type="application/octet-stream", timeout_seconds=11)
    assert invalid.value.code == "VALIDATION_ERROR"
