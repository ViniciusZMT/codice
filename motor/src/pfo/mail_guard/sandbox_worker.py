"""Disposable, bounded parsers for untrusted mail attachments (FR-061)."""

from __future__ import annotations

import codecs
import contextlib
import ctypes
import hashlib
import hmac
import http.client
import io
import json
import logging
import os
import re
import signal
import socket
import sqlite3
import stat
import struct
import subprocess
import sys
import sysconfig
import unicodedata
import urllib.request
import zipfile
import zlib
from collections.abc import Iterator
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Literal, NoReturn, TypedDict, cast
from urllib.parse import urlsplit
from xml.parsers import expat

import pypdf
from pypdf import PdfReader
from pypdf.errors import PyPdfError
from pypdf.generic import (
    ArrayObject,
    ByteStringObject,
    DictionaryObject,
    EncodedStreamObject,
    IndirectObject,
    StreamObject,
    read_object,
)

from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.mail_guard.blob_store import CHUNK_BYTES, open_blob_stream, record_mail_audit
from pfo.storage.db import transaction

if sys.platform != "win32":
    import resource

MAX_RAM_BYTES = 256 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
MAX_EXPANSION_RATIO = 20
TIMEOUT_SECONDS = 10
_MAX_PASSWORD = 1024
_MAX_HEADER = 4096
_MAX_OUTPUT = 4 * 1024 * 1024
_MAX_TEXT = 256_000
_MAX_ZIP_ENTRIES = 64
_ZIP_TRAILER = struct.Struct("<4s4H2LH")
_ZIP_LOCAL = struct.Struct("<4s5H3I2H")
_ZIP_CENTRAL_BYTES = 46
_ZIP_MAGIC = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")
_DTD = re.compile(rb"<!\s*(?:DOCTYPE|ENTITY|ELEMENT|ATTLIST|NOTATION)\b", re.I | re.ASCII)
_XML_EXTERNAL = (
    "http://www.w3.org/2001/XMLSchema-instance}",
    "http://www.w3.org/2001/XInclude}",
)
_ACTIVE_PDF = frozenset({"/JS", "/JavaScript", "/OpenAction", "/AA", "/Launch", "/RichMedia"})
_PDF_MAGIC = b"%PDF-"
_PDF_SPACE = b" \t\r\n\x0c"
_PDF_EOF = re.compile(rb"startxref[ \t\r\n]+([0-9]{1,10})[ \t\r\n]+%%EOF[ \t\r\n]*\Z")
_PDF_HEADER = re.compile(rb"%PDF-[12]\.[0-9][\r\n]+(?:%[\x80-\xff]{4}[\r\n]+)?\s*\Z")
_PDF_XREF = re.compile(
    rb"xref[ \t\r\n]+(?:[0-9]+ [0-9]+[ \t]*[\r\n]+"
    rb"(?:[0-9]{10} [0-9]{5} [nf][ \t]*[\r\n]+)+)+trailer[ \t\r\n]*"
)
_PDF_OPAQUE = _ACTIVE_PDF | frozenset(
    {
        "/AcroForm",
        "/AF",
        "/Annots",
        "/EmbeddedFiles",
        "/EmbeddedFile",
        "/Filespec",
        "/XFA",
        "/XObject",
        "/Image",
        "/Metadata",
        "/EF",
        "/Encrypt",
        "/Collection",
        "/FFilter",
        "/FDecodeParms",
    }
)
_PDF_TEXT_OPS = frozenset(
    b"BT ET Tc Tw Tz TL Tf Tr Ts Td TD Tm T* Tj TJ ' \" q Q cm g G rg RG k K".split()
)

ParseStatus = Literal["PARSED", "LOCKED", "UNSUPPORTED", "SANDBOX_REJECTED"]
JsonValue = str | int | bool | None | list["JsonValue"] | dict[str, "JsonValue"]


class SandboxResult(TypedDict):
    parse_status: ParseStatus
    reason: str | None
    mime_type: str
    data: dict[str, JsonValue]


@dataclass(frozen=True, slots=True)
class _Limits:
    timeout_seconds: int
    max_ram_bytes: int
    max_expansion_ratio: int
    max_uncompressed_bytes: int
    inspect_dlp: bool = False


def _limits(
    timeout: object, ram: object, ratio: object, expanded: object, inspect_dlp: object = False
) -> _Limits:
    def bounded(value: object, max_value: int) -> int:
        if type(value) is not int or not 1 <= value <= max_value:
            raise PfoError("VALIDATION_ERROR", "Limite do sandbox inválido ou acima do teto.")
        return value

    if type(inspect_dlp) is not bool:
        raise PfoError("VALIDATION_ERROR", "Modo de inspeção do sandbox inválido.")
    return _Limits(
        bounded(timeout, TIMEOUT_SECONDS),
        bounded(ram, MAX_RAM_BYTES),
        bounded(ratio, MAX_EXPANSION_RATIO),
        bounded(expanded, MAX_UNCOMPRESSED_BYTES),
        inspect_dlp,
    )


def _result(
    status: ParseStatus,
    mime: str,
    *,
    reason: str | None = None,
    data: dict[str, JsonValue] | None = None,
) -> SandboxResult:
    return {"parse_status": status, "reason": reason, "mime_type": mime, "data": data or {}}


class _Rejected(Exception):
    """Fixed reason codes only; never put attachment contents in an exception."""


def _mime(value: object) -> str:
    if not isinstance(value, str) or len(value) > 128:
        raise PfoError("VALIDATION_ERROR", "Tipo MIME inválido.")
    value = value.partition(";")[0].strip().lower()
    if not re.fullmatch(r"[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+", value):
        raise PfoError("VALIDATION_ERROR", "Tipo MIME inválido.")
    return value


def _filename(value: object) -> str:
    if not isinstance(value, str) or len(value) > 1024:
        raise PfoError("VALIDATION_ERROR", "Nome de anexo inválido.")
    leaf = value.replace("\\", "/").rsplit("/", 1)[-1]
    return _clean(leaf, multiline=False)[:255]


def _clean(value: str, *, multiline: bool = True) -> str:
    return "".join(
        c for c in value if (multiline and c in "\n\t") or unicodedata.category(c)[0] != "C"
    )


def _label(payload: bytes, mime: str, filename: str) -> str:
    head = payload[:1024]
    if _PDF_MAGIC in head[:8]:
        return "application/pdf"
    if head.startswith(_ZIP_MAGIC):
        return "application/zip"
    prefix = head.removeprefix(b"\xef\xbb\xbf").lstrip()
    if prefix.upper().startswith(b"BEGIN:VCALENDAR"):
        return "text/calendar"
    if prefix.startswith(b"<?xml"):
        return "application/xml"
    if mime in {"application/xhtml+xml", "text/html"}:
        return "text/html"
    if mime in {"application/xml", "text/xml"} or mime.endswith("+xml"):
        return "application/xml"
    suffix = PurePosixPath(filename).suffix.lower()
    return {
        ".xml": "application/xml",
        ".pdf": "application/pdf",
        ".zip": "application/zip",
        ".ics": "text/calendar",
        ".html": "text/html",
        ".htm": "text/html",
        ".txt": "text/plain",
    }.get(suffix, mime)


class _Text:
    def __init__(self, budget: int = _MAX_TEXT) -> None:
        self._budget = budget
        self.parts: list[str] = []

    def add(self, value: str) -> None:
        if not value:
            return
        self._budget -= len(value)
        if self._budget < 0:
            raise _Rejected("TEXT_OUTPUT_LIMIT")
        self.parts.append(_clean(value))

    def text(self) -> str:
        return "".join(self.parts)


class _HTML(HTMLParser):
    _hidden = frozenset({"script", "style", "iframe", "object", "embed"})
    _blocks = frozenset({"div", "p", "br", "li", "tr", "section", "h1", "h2", "h3"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip: list[str] = []
        self.text = _Text()
        self.domains: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._hidden and tag != "embed":
            if len(self._skip) >= 32:
                raise _Rejected("HTML_STRUCTURE_LIMIT")
            self._skip.append(tag)
        if self._skip:
            return
        if tag in self._blocks:
            self.text.add("\n")
        if tag == "a":
            link = next((val for key, val in attrs if key == "href" and val), None)
            if link and len(link) <= 2048 and not any(ord(c) < 32 for c in link):
                try:
                    parsed = urlsplit(link)
                    domain = parsed.hostname
                    if (
                        parsed.scheme in ("http", "https")
                        and parsed.username is None
                        and parsed.password is None
                        and domain
                        and len(domain) <= 253
                        and re.fullmatch(r"[a-z0-9.-]+", domain, re.I | re.ASCII)
                        and len(self.domains) < 128
                    ):
                        self.domains.add(domain)
                except ValueError:
                    pass

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in self._hidden:
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if self._skip:
            if tag == self._skip[-1]:
                self._skip.pop()
        elif tag in self._blocks:
            self.text.add("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.text.add(data)


def _html(payload: bytes) -> dict[str, JsonValue]:
    parser = _HTML()
    decoder = codecs.getincrementaldecoder("utf-8-sig")(errors="replace")
    for offset in range(0, len(payload), CHUNK_BYTES):
        parser.feed(decoder.decode(payload[offset : offset + CHUNK_BYTES]))
        if len(parser.rawdata) > CHUNK_BYTES:
            raise _Rejected("HTML_STRUCTURE_LIMIT")
    parser.feed(decoder.decode(b"", final=True))
    parser.close()
    domains: list[JsonValue] = list(sorted(parser.domains))
    return {"text": parser.text.text().strip(), "link_domains": domains}


@dataclass(slots=True)
class _XmlNode:
    tag: str
    attrs: dict[str, JsonValue]
    text: list[str] = field(default_factory=list)
    children: list[JsonValue] = field(default_factory=list)

    def as_data(self) -> dict[str, JsonValue]:
        return {
            "tag": self.tag,
            "attributes": self.attrs,
            "text": "".join(self.text),
            "children": self.children,
        }


def _xml(payload: bytes) -> dict[str, JsonValue]:
    # Check declarations before feeding any bytes to Expat, including UTF-16.
    if _DTD.search(payload.replace(b"\x00", b"")):
        raise _Rejected("XML_DTD_XXE_BLOCKED")
    parser = expat.ParserCreate(namespace_separator="}")
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    stack: list[_XmlNode] = []
    root: dict[str, JsonValue] | None = None
    budget, nodes = _MAX_TEXT, 0

    def deny(*_: object) -> NoReturn:
        raise _Rejected("XML_DTD_XXE_BLOCKED")

    def charge(size: int) -> None:
        nonlocal budget
        budget -= size
        if budget < 0:
            raise _Rejected("XML_STRUCTURE_LIMIT")

    def start(name: str, attrs: dict[str, str]) -> None:
        nonlocal nodes
        nodes += 1
        if name.startswith(_XML_EXTERNAL[1]) or any(
            key
            in (_XML_EXTERNAL[0] + "schemaLocation", _XML_EXTERNAL[0] + "noNamespaceSchemaLocation")
            for key in attrs
        ):
            deny()
        if nodes > 4000 or len(stack) >= 32 or len(attrs) > 32:
            raise _Rejected("XML_STRUCTURE_LIMIT")
        charge(len(name) + sum(len(k) + len(v) for k, v in attrs.items()))
        stack.append(_XmlNode(name, {k: _clean(v) for k, v in attrs.items()}))

    def end(_: str) -> None:
        nonlocal root
        node = stack.pop().as_data()
        if stack:
            stack[-1].children.append(node)
        else:
            root = node

    def on_text(value: str) -> None:
        if stack:
            charge(len(value))
            stack[-1].text.append(_clean(value))

    parser.StartDoctypeDeclHandler = deny
    parser.EntityDeclHandler = deny
    parser.UnparsedEntityDeclHandler = deny
    parser.ExternalEntityRefHandler = deny
    parser.SkippedEntityHandler = deny
    parser.ProcessingInstructionHandler = deny
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = on_text
    for offset in range(0, len(payload), CHUNK_BYTES):
        parser.Parse(payload[offset : offset + CHUNK_BYTES], False)
    parser.Parse(b"", True)
    if root is None:
        raise _Rejected("XML_INVALID")
    return {"root": root}


_ICS_FIELDS = {
    "SUMMARY": "summary",
    "DTSTART": "dtstart",
    "DTEND": "dtend",
    "ORGANIZER": "organizer",
    "UID": "uid",
    "LOCATION": "location",
    "METHOD": "method",
    "DESCRIPTION": "description_sanitized",
}


def _ics_property(line: str) -> tuple[str, str]:
    quoted = False
    for i, char in enumerate(line):
        if char == '"':
            quoted = not quoted
        elif char == ":" and not quoted:
            return line[:i].split(";", 1)[0].upper(), line[i + 1 :]
    raise _Rejected("ICS_INVALID")


def _ics_lines(payload: bytes) -> Iterator[str]:
    pending = ""
    with io.TextIOWrapper(io.BytesIO(payload), encoding="utf-8-sig", newline=None) as stream:
        while line := stream.readline(8193):
            if len(line) > 8192:
                raise _Rejected("ICS_STRUCTURE_LIMIT")
            line = line.removesuffix("\n")
            if line.startswith((" ", "\t")):
                pending += line[1:]
                if len(pending) > 8192:
                    raise _Rejected("ICS_STRUCTURE_LIMIT")
            else:
                if pending:
                    yield pending
                pending = line
        if pending:
            yield pending


def _ics(payload: bytes) -> dict[str, JsonValue]:
    stack: list[str] = []
    events: list[JsonValue] = []
    event: dict[str, JsonValue] | None = None
    method: str | None = None
    seen_root = False
    budget = _MAX_TEXT
    for line in _ics_lines(payload):
        name, val = _ics_property(line)
        if name == "BEGIN":
            component = val.upper()
            if len(stack) >= 12 or not re.fullmatch(r"[A-Z0-9-]{1,40}", component):
                raise _Rejected("ICS_STRUCTURE_LIMIT")
            if not stack:
                if component != "VCALENDAR" or seen_root:
                    raise _Rejected("ICS_INVALID")
                seen_root = True
            elif stack == ["VCALENDAR"] and component == "VEVENT":
                event = {}
            stack.append(component)
        elif name == "END":
            if not stack or stack.pop() != val.upper():
                raise _Rejected("ICS_INVALID")
            if stack == ["VCALENDAR"] and val.upper() == "VEVENT" and event is not None:
                events.append(event)
                event = None
                if len(events) > 100:
                    raise _Rejected("ICS_STRUCTURE_LIMIT")
        elif stack == ["VCALENDAR"] and name == "METHOD":
            method = _clean(val, multiline=False)[:32]
        elif stack == ["VCALENDAR", "VEVENT"] and event is not None and name in _ICS_FIELDS:
            field_name = _ICS_FIELDS[name]
            if field_name not in event:
                content = re.sub(
                    r"\\([nN,;\\])", lambda m: "\n" if m[1].lower() == "n" else m[1], val
                )
                budget -= len(content)
                if budget < 0:
                    raise _Rejected("TEXT_OUTPUT_LIMIT")
                event[field_name] = _clean(content)
    if stack or not seen_root:
        raise _Rejected("ICS_INVALID")
    for entry in events:
        if isinstance(entry, dict):
            entry.setdefault("method", method)
    return {"inert_only": True, "method": method, "events": events}


def _pdf_active(root: DictionaryObject) -> bool:
    pending: list[tuple[object, int]] = [(root, 0)]
    seen: set[tuple[int, int]] = set()
    walked = 0
    active = False
    while pending:
        item, depth = pending.pop()
        if isinstance(item, IndirectObject):
            key = (item.idnum, item.generation)
            if key in seen:
                continue
            seen.add(key)
            item = item.get_object()
        walked += 1
        if walked > 20_000 or depth > 64 or len(pending) > 20_000:
            raise _Rejected("PDF_STRUCTURE_LIMIT")
        if isinstance(item, DictionaryObject):
            active |= any(str(key) in _ACTIVE_PDF for key in item)
            pending.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, ArrayObject):
            pending.extend((child, depth + 1) for child in item)
        elif isinstance(item, str):
            active |= item in _ACTIVE_PDF
    return active


def _pdf_dlp_values(value: object, text: _Text, *, depth: int = 0) -> bool:
    """Scan decoded PDF strings and flag structures whose contents cannot be inspected."""
    if depth > 64 or isinstance(value, ByteStringObject):
        return False
    if isinstance(value, DictionaryObject):
        covered = _PDF_OPAQUE.isdisjoint(value.keys())
        for key, child in value.items():
            if isinstance(child, str):
                text.add(f"{str(key).lstrip('/')}={child}\n")
            covered &= _pdf_dlp_values(child, text, depth=depth + 1)
        return covered
    if isinstance(value, list):
        covered = True
        for child in value:
            covered &= _pdf_dlp_values(child, text, depth=depth + 1)
        return covered
    if isinstance(value, str):
        text.add(value + "\n")
        return value not in _PDF_OPAQUE
    return True


def _pdf_dlp_objects(
    payload: bytes, reader: PdfReader, page_streams: set[tuple[int, int]], text: _Text
) -> bool:
    # Permit a single classic xref with no gaps beyond PDF whitespace. This
    # rules out unseen streams in older revisions, unattested object streams,
    # polyglot prefixes/suffixes and objects omitted from the cross-reference.
    eof = _PDF_EOF.search(payload, max(0, len(payload) - 512))
    if eof is None or reader.xref_objStm or "/Prev" in reader.trailer:
        return False
    end = int(eof[1])
    xref = _PDF_XREF.match(payload, end, eof.start())
    if xref is None:
        return False
    offsets = sorted(
        (start, obj_id, generation)
        for generation, entries in reader.xref.items()
        for obj_id, start in entries.items()
        if obj_id and not reader.xref_free_entry.get(generation, {}).get(obj_id)
    )
    if not offsets or len(offsets) > 20_000 or not 0 < offsets[0][0] < end:
        return False
    if _PDF_HEADER.fullmatch(payload, 0, offsets[0][0]) is None:
        return False
    covered = True
    with io.BytesIO(payload) as source:
        source.seek(xref.end())
        trailer = read_object(source, reader)
        if source.tell() > eof.start() or payload[source.tell() : eof.start()].strip(_PDF_SPACE):
            return False
        covered &= _pdf_dlp_values(trailer, text)
        for index, (start, obj_id, generation) in enumerate(offsets):
            following = offsets[index + 1][0] if index + 1 < len(offsets) else end
            if not start < following <= end:
                return False
            source.seek(start)
            if reader.read_object_header(source) != (obj_id, generation):
                return False
            value = read_object(source, reader)
            after = source.tell()
            if after >= following or payload[after:following].strip(_PDF_SPACE) != b"endobj":
                return False
            if isinstance(value, StreamObject):
                if (obj_id, generation) not in page_streams or "/F" in value:
                    covered = False
                elif isinstance(value, EncodedStreamObject):
                    covered &= value.get("/Filter") == "/FlateDecode" and _deflate_covers(
                        value._data, decoded_size=len(value.get_data()), wbits=15
                    )
            covered &= _pdf_dlp_values(value, text)
    return covered


def _pdf_page_streams(value: object, refs: set[tuple[int, int]]) -> bool:
    if isinstance(value, IndirectObject):
        resolved = value.get_object()
        if isinstance(resolved, StreamObject):
            refs.add((value.idnum, value.generation))
            # A page content stream is interpreted as PDF operators. Filter
            # parameters can hide unrelated payloads, so only plain or Flate data is covered.
            return (
                resolved.get("/Filter") in (None, "/FlateDecode") and "/DecodeParms" not in resolved
            )
        value = resolved
    if not isinstance(value, ArrayObject):
        return False
    return all(
        isinstance(child, IndirectObject)
        and isinstance(child.get_object(), StreamObject)
        and _pdf_page_streams(child, refs)
        for child in value
    )


@contextlib.contextmanager
def _pdf_expansion(limits: _Limits, budget: int) -> Iterator[None]:
    original = EncodedStreamObject.get_data
    method = original.__name__
    decoded: set[int] = set()
    total = 0

    def guarded(stream: EncodedStreamObject) -> bytes:
        nonlocal total
        result = original(stream)
        # Compare bytes actually decoded, not a PDF's attacker-controlled /Length.
        if len(result) > len(stream._data) * limits.max_expansion_ratio or len(result) > budget:
            raise _Rejected("PDF_EXPANSION_LIMIT")
        if id(stream) not in decoded:
            decoded.add(id(stream))
            total += len(result)
            if total > budget or len(decoded) > 10_000:
                raise _Rejected("PDF_EXPANSION_LIMIT")
        return result

    setattr(EncodedStreamObject, method, guarded)
    try:
        yield
    finally:
        setattr(EncodedStreamObject, method, original)


def _pdf(payload: bytes, password: bytes | None, limits: _Limits) -> SandboxResult:
    mime = "application/pdf"
    configure = getattr(pypdf, "apply_configuration", None)
    if not callable(configure):
        raise _Rejected("PDF_LIMITS_UNAVAILABLE")
    budget = min(limits.max_uncompressed_bytes, len(payload) * limits.max_expansion_ratio)
    if not budget:
        raise _Rejected("PDF_INVALID")
    with (
        configure(
            disable_legacy_handling=True,
            maximum_declared_stream_length=budget,
            array_based_stream_maximum_output_length=budget,
            zlib_maximum_output_length=budget,
            brotli_maximum_output_length=budget,
            lzw_maximum_output_length=budget,
            run_length_maximum_output_length=budget,
            jbig2_maximum_output_length=budget,
            stream_decoding_work_maximum_length=budget,
            stream_parsing_work_maximum_count=200_000,
            xform_maximum_invocations_per_extraction=64,
            page_tree_maximum_entries=2000,
            jbig2dec_binary=None,
        ),
        _pdf_expansion(limits, budget),
        io.BytesIO(payload) as pdf_stream,
    ):
        reader = PdfReader(pdf_stream, strict=True, xref_stream_maximum_entries=20_000)
        if reader.is_encrypted:
            if password is None:
                return _result("LOCKED", mime, reason="PDF_ENCRYPTED_LOCKED")
            if not reader.decrypt(password):
                return _result("LOCKED", mime, reason="PDF_WRONG_PASSWORD")
        if len(reader.pages) > 50:
            raise _Rejected("PDF_STRUCTURE_LIMIT")
        active = _pdf_active(reader.trailer)
        text = _Text()
        inspection = _Text()
        page_streams: set[tuple[int, int]] = set()
        covered = not active
        total_page_bytes = 0
        for page in reader.pages:
            page_stream = page.get_contents()
            page_bytes = page_stream.get_data() if page_stream is not None else b""
            total_page_bytes += len(page_bytes)
            if total_page_bytes > budget:
                raise _Rejected("PDF_EXPANSION_LIMIT")
            if limits.inspect_dlp and page_stream is not None:
                try:
                    covered &= _pdf_page_streams(page.raw_get("/Contents"), page_streams)
                    inspection.add(page_bytes.decode("latin-1") + "\n")
                    for operands, operator in page_stream.operations:
                        covered &= operator in _PDF_TEXT_OPS
                        covered &= _pdf_dlp_values(operands, inspection)
                except _Rejected:
                    covered = False

            def visit(fragment: str, *_: object) -> None:
                text.add(fragment)

            page.extract_text(visitor_text=visit)
            text.add("\n")
        data: dict[str, JsonValue] = {
            "text": text.text().strip(),
            "active_content_detected": active,
        }
        if limits.inspect_dlp:
            try:
                covered &= _pdf_dlp_objects(payload, reader, page_streams, inspection)
            except (_Rejected, PyPdfError, ValueError, EOFError, RecursionError):
                covered = False
            data["dlp_text"] = inspection.text()
            data["dlp_opaque"] = not covered
        return _result("PARSED", mime, data=data)


def _zip_preflight(payload: bytes) -> tuple[int, int, int]:
    # This worker has no use for multi-disk or ZIP64 archives. Validate the
    # central directory budget before ZipFile builds its list of file objects.
    tail = payload[-(65_535 + _ZIP_TRAILER.size) :]
    at = tail.rfind(b"PK\x05\x06")
    if at < 0 or len(tail) - at < _ZIP_TRAILER.size:
        raise _Rejected("ZIP_INVALID")
    _, disk, cd_disk, count_disk, count, length, offset, comment = _ZIP_TRAILER.unpack_from(
        tail, at
    )
    if (
        disk
        or cd_disk
        or count_disk != count
        or count > _MAX_ZIP_ENTRIES
        or length > 256 * 1024
        or comment != len(tail) - at - _ZIP_TRAILER.size
        or offset + length != len(payload) - len(tail) + at
    ):
        raise _Rejected("ZIP_STRUCTURE_LIMIT")
    return offset, length, count


def _zip_name(entry: zipfile.ZipInfo) -> str:
    name = entry.orig_filename
    parts = name.rstrip("/").split("/")
    if (
        not name
        or name.startswith("/")
        or "\\" in name
        or ":" in name
        or len(name) > 512
        or _clean(name, multiline=False) != name
        or any(part in ("", ".", "..") or part.endswith((".", " ")) for part in parts)
        or stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG, stat.S_IFDIR)
    ):
        raise _Rejected("ZIP_UNSAFE_PATH")
    return name


def _deflate_covers(data: bytes, *, decoded_size: int, wbits: int) -> bool:
    """Require one complete deflate stream with no ignored trailer or concatenation."""
    decoder = zlib.decompressobj(wbits)
    emitted = 0
    try:
        for offset in range(0, len(data), CHUNK_BYTES):
            chunk = data[offset : offset + CHUNK_BYTES]
            if decoder.eof:
                return False
            while chunk:
                emitted += len(decoder.decompress(chunk, CHUNK_BYTES))
                if emitted > decoded_size or decoder.unused_data:
                    return False
                chunk = decoder.unconsumed_tail
    except zlib.error:
        return False
    return decoder.eof and emitted == decoded_size


def _zip_dlp_layout(
    payload: bytes,
    archive: zipfile.ZipFile,
    infos: list[zipfile.ZipInfo],
    directory: tuple[int, int, int],
) -> bool:
    directory_offset, directory_size, directory_count = directory
    # No silent metadata, local extras, split archives, prepended data, gaps,
    # secondary files after a compressed stream, or trailing directory records.
    if archive.comment or not infos or len(infos) != directory_count:
        return False
    cursor = central_bytes = 0
    names: set[str] = set()
    for entry in sorted(infos, key=lambda item: item.header_offset):
        if (
            entry.header_offset != cursor
            or entry.extra
            or entry.comment
            or entry.flag_bits & ~0x806  # only UTF-8 and deflate compression level
            or entry.orig_filename.casefold() in names
            or cursor + _ZIP_LOCAL.size > directory_offset
        ):
            return False
        names.add(entry.orig_filename.casefold())
        magic, _, flags, method, _, _, crc, compressed, expanded, size, extra = (
            _ZIP_LOCAL.unpack_from(payload, cursor)
        )
        name = entry.orig_filename.encode("utf-8" if flags & 0x800 else "cp437")
        offset = cursor + _ZIP_LOCAL.size
        start = offset + size
        cursor = start + compressed
        if (
            magic != b"PK\x03\x04"
            or flags != entry.flag_bits
            or method != entry.compress_type
            or crc != entry.CRC
            or compressed != entry.compress_size
            or expanded != entry.file_size
            or extra
            or cursor > directory_offset
            or payload[offset:start] != name
        ):
            return False
        central_bytes += _ZIP_CENTRAL_BYTES + len(name)
        if method == zipfile.ZIP_STORED and compressed == expanded:
            continue
        if (
            method != zipfile.ZIP_DEFLATED
            or expanded > compressed * MAX_EXPANSION_RATIO
            or not _deflate_covers(payload[start:cursor], decoded_size=expanded, wbits=-15)
        ):
            return False
    return cursor == directory_offset and central_bytes == directory_size


def _zip_extract_entry(
    archive: zipfile.ZipFile,
    entry: zipfile.ZipInfo,
    name: str,
    limits: _Limits,
    remaining: int,
) -> SandboxResult:
    if entry.flag_bits & 1:
        raise _Rejected("ZIP_ENCRYPTED_ENTRY")
    if entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        raise _Rejected("ZIP_COMPRESSION_UNSUPPORTED")
    allowed_size = min(remaining, entry.compress_size * limits.max_expansion_ratio)
    if entry.file_size > allowed_size:
        raise _Rejected("ZIP_EXPANSION_LIMIT")
    mime = _label(b"", "application/octet-stream", name)
    if mime == "application/zip":
        raise _Rejected("ZIP_NESTED_ARCHIVE")
    count = 0
    content = bytearray()
    with archive.open(entry) as stream:
        chunk = stream.read(CHUNK_BYTES)
        if chunk.startswith(_ZIP_MAGIC):
            raise _Rejected("ZIP_NESTED_ARCHIVE")
        if limits.inspect_dlp or mime == "application/octet-stream":
            mime = _label(chunk, mime, name)
        keep = mime in {"application/xml", "application/pdf", "text/calendar", "text/plain"}
        if limits.inspect_dlp and mime == "text/html":
            keep = True
        while chunk:
            count += len(chunk)
            if count > allowed_size:
                raise _Rejected("ZIP_EXPANSION_LIMIT")
            if keep:
                content.extend(chunk)
            chunk = stream.read(CHUNK_BYTES)
    if count != entry.file_size:
        raise _Rejected("ZIP_INVALID")
    if not keep:
        return _result("UNSUPPORTED", mime, reason="FORMAT_UNSUPPORTED")
    return _parse(bytes(content), mime, None, limits)


def _zip(payload: bytes, limits: _Limits) -> dict[str, JsonValue]:
    directory = _zip_preflight(payload)
    entries: list[JsonValue] = []
    names: list[JsonValue] = []
    expanded, emitted = 0, 0
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        infos = archive.infolist()
        if len(infos) > _MAX_ZIP_ENTRIES:
            raise _Rejected("ZIP_STRUCTURE_LIMIT")
        if sum(item.file_size for item in infos) > limits.max_uncompressed_bytes:
            raise _Rejected("ZIP_EXPANSION_LIMIT")
        opaque = limits.inspect_dlp and not _zip_dlp_layout(payload, archive, infos, directory)
        for entry in infos:
            name = ""
            try:
                name = _zip_name(entry)
                if limits.inspect_dlp:
                    names.append(name)
                if entry.flag_bits & 1:
                    raise _Rejected("ZIP_ENCRYPTED_ENTRY")
                if entry.is_dir():
                    if entry.file_size:
                        raise _Rejected("ZIP_INVALID")
                    continue
                nested = _zip_extract_entry(
                    archive, entry, name, limits, limits.max_uncompressed_bytes - expanded
                )
            except (_Rejected, zipfile.BadZipFile, zlib.error, UnicodeError):
                if not limits.inspect_dlp:
                    raise
                # An opaque member must not suppress classification of accessible siblings.
                opaque = True
                continue
            finally:
                expanded += entry.file_size
            if nested["parse_status"] == "SANDBOX_REJECTED" and not limits.inspect_dlp:
                raise _Rejected(nested["reason"] or "ZIP_ENTRY_REJECTED")
            leaf: dict[str, JsonValue] = {
                "filename": PurePosixPath(name).name,
                "mime_type": nested["mime_type"],
                "parse_status": nested["parse_status"],
                "reason": nested["reason"],
                "data": nested["data"],
            }
            size = len(json.dumps(leaf, ensure_ascii=False).encode())
            if emitted + size > _MAX_OUTPUT // 2:
                if not limits.inspect_dlp:
                    raise _Rejected("SANDBOX_OUTPUT_LIMIT")
                opaque = True
                continue
            emitted += size
            entries.append(leaf)
    if limits.inspect_dlp:
        return {"entries": entries, "dlp_names": names, "dlp_opaque": opaque or not entries}
    return {"entries": entries}


def _parse(payload: bytes, mime: str, password: bytes | None, limits: _Limits) -> SandboxResult:
    try:
        if mime == "application/pdf":
            return _pdf(payload, password, limits)
        if mime == "application/xml":
            data = _xml(payload)
        elif mime == "application/zip":
            data = _zip(payload, limits)
        elif mime == "text/calendar":
            data = _ics(payload)
        elif mime == "text/html":
            data = _html(payload)
        elif mime == "text/plain":
            if len(payload) > _MAX_TEXT:
                raise _Rejected("TEXT_OUTPUT_LIMIT")
            data = {"text": _clean(payload.decode("utf-8-sig"))}
        else:
            return _result("UNSUPPORTED", mime, reason="FORMAT_UNSUPPORTED")
        if limits.inspect_dlp and mime != "application/zip":
            _inspect_raw_text(payload, mime, data)
        return _result("PARSED", mime, data=data)
    except _Rejected as exc:
        return _result("SANDBOX_REJECTED", mime, reason=str(exc))
    except expat.ExpatError:
        return _result("SANDBOX_REJECTED", mime, reason="XML_INVALID")
    except (PyPdfError, zipfile.BadZipFile, UnicodeError, ValueError, EOFError, RecursionError):
        return _result("SANDBOX_REJECTED", mime, reason="MALFORMED_ATTACHMENT")
    except PermissionError:
        return _result("SANDBOX_REJECTED", mime, reason="SANDBOX_POLICY_BLOCKED")
    except MemoryError:
        return _result("SANDBOX_REJECTED", mime, reason="SANDBOX_MEMORY_LIMIT")


def _inspect_raw_text(payload: bytes, mime: str, data: dict[str, JsonValue]) -> None:
    """Cover comments, attributes, and other text that a presentation parser may omit."""
    encoding = "utf-8-sig"
    if mime == "application/xml":
        if payload.startswith((b"\xff\xfe", b"\xfe\xff")):
            encoding = "utf-16"
        elif payload.startswith(b"\x00<"):
            encoding = "utf-16-be"
        elif payload.startswith(b"<\x00"):
            encoding = "utf-16-le"
    try:
        raw = payload.decode(encoding)
    except UnicodeError:
        data["dlp_opaque"] = True
        return
    if len(raw) > _MAX_TEXT:
        data["dlp_opaque"] = True
        return
    raw = raw.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _clean(raw)
    data["dlp_text"] = cleaned
    data["dlp_opaque"] = cleaned != raw


def _deny_network(*_: object, **__: object) -> NoReturn:
    raise PermissionError("SANDBOX_NETWORK_BLOCKED")


def _lock_down() -> None:
    """Install the child-only Python I/O barrier before opening the input pipe."""
    # These codecs can otherwise be imported lazily during the first parse.
    for name in ("utf-8-sig", "utf-16", "utf-16-le", "utf-16-be", "cp1252", "latin-1", "cp437"):
        codecs.lookup(name)
    for obj, name in (
        (socket, "socket"),
        (socket, "create_connection"),
        (socket, "getaddrinfo"),
        (urllib.request, "urlopen"),
        (http.client, "HTTPConnection"),
        (http.client, "HTTPSConnection"),
    ):
        setattr(obj, name, _deny_network)

    def audit(event: str, _: tuple[object, ...]) -> None:
        if event.startswith("socket."):
            _deny_network()
        if event in {
            "open",
            "os.chdir",
            "os.listdir",
            "os.scandir",
            "os.system",
            "os.exec",
            "os.fork",
            "ctypes.dlopen",
            "ctypes.dlsym",
        } or event.startswith(
            (
                "sqlite3.",
                "subprocess.",
                "os.spawn",
                "os.posix_spawn",
                "os.remove",
                "os.mkdir",
                "os.rmdir",
                "os.rename",
                "os.link",
                "os.symlink",
                "os.chmod",
                "os.chown",
                "os.fork",
                "os.truncate",
                "os.utime",
                "winreg.",
            )
        ):
            raise PermissionError("SANDBOX_IO_BLOCKED")

    logging.disable(logging.CRITICAL)
    sys.addaudithook(audit)


def _posix_limits(limits: _Limits) -> None:
    if sys.platform != "win32":
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        for name, limit in (
            (resource.RLIMIT_AS, limits.max_ram_bytes),
            (resource.RLIMIT_CPU, limits.timeout_seconds),
        ):
            soft, hard = resource.getrlimit(name)
            cap = min(limit, *(v for v in (hard, soft, limit) if v != resource.RLIM_INFINITY))
            resource.setrlimit(name, (cap, cap))


def _receive(stream: BinaryIO) -> tuple[dict[str, object], _Limits]:
    raw_length = stream.read(4)
    if len(raw_length) != 4:
        raise _Rejected("SANDBOX_PROTOCOL_ERROR")
    size = int.from_bytes(raw_length, "big")
    if not 1 <= size <= _MAX_HEADER:
        raise _Rejected("SANDBOX_PROTOCOL_ERROR")
    header = json.loads(stream.read(size))
    if not isinstance(header, dict):
        raise _Rejected("SANDBOX_PROTOCOL_ERROR")
    limits = _limits(
        header.get("timeout"),
        header.get("ram"),
        header.get("ratio"),
        header.get("expanded"),
        header.get("inspect_dlp", False),
    )
    return header, limits


def _child() -> SandboxResult:
    pipe = sys.stdin.buffer
    header, limits = _receive(pipe)
    _posix_limits(limits)
    _check_worker_job(limits)
    mime, filename = _mime(header.get("mime")), _filename(header.get("filename"))
    password_size, size = header.get("password_size"), header.get("size")
    if (
        type(password_size) is not int
        or not -1 <= password_size <= _MAX_PASSWORD
        or type(size) is not int
        or not 0 <= size <= limits.max_uncompressed_bytes
    ):
        raise _Rejected("SANDBOX_INPUT_LIMIT")
    password = pipe.read(password_size) if password_size >= 0 else None
    payload = pipe.read(size)
    if (
        len(payload) != size
        or (password is not None and len(password) != password_size)
        or pipe.read(1)
    ):
        raise _Rejected("SANDBOX_PROTOCOL_ERROR")
    return _parse(payload, _label(payload, mime, filename), password, limits)


def main() -> int:
    # No arguments other than the module itself and no paths from stdin.
    try:
        _lock_down()
        result = _child()
    except _Rejected as exc:
        result = _result("SANDBOX_REJECTED", "application/octet-stream", reason=str(exc))
    except MemoryError:
        result = _result(
            "SANDBOX_REJECTED", "application/octet-stream", reason="SANDBOX_MEMORY_LIMIT"
        )
    except Exception:
        result = _result(
            "SANDBOX_REJECTED", "application/octet-stream", reason="SANDBOX_WORKER_FAILURE"
        )
    encoded = json.dumps(result, ensure_ascii=False, allow_nan=False).encode()
    if len(encoded) > _MAX_OUTPUT:
        encoded = json.dumps(
            _result("SANDBOX_REJECTED", result["mime_type"], reason="SANDBOX_OUTPUT_LIMIT")
        ).encode()
    sys.stdout.buffer.write(encoded)
    return 0


if sys.platform == "win32":
    from ctypes import wintypes

    class _BasicJob(ctypes.Structure):
        _fields_ = [
            ("process_time", ctypes.c_longlong),
            ("job_time", ctypes.c_longlong),
            ("flags", wintypes.DWORD),
            ("minimum_ws", ctypes.c_size_t),
            ("maximum_ws", ctypes.c_size_t),
            ("active_process_limit", wintypes.DWORD),
            ("affinity", ctypes.c_size_t),
            ("priority", wintypes.DWORD),
            ("scheduling", wintypes.DWORD),
        ]

    class _ExtendedJob(ctypes.Structure):
        _fields_ = [
            ("basic", _BasicJob),
            ("io", ctypes.c_ulonglong * 6),
            ("process_memory", ctypes.c_size_t),
            ("job_memory", ctypes.c_size_t),
            ("peak_process", ctypes.c_size_t),
            ("peak_job", ctypes.c_size_t),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _create_job = _kernel32.CreateJobObjectW
    _create_job.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    _create_job.restype = wintypes.HANDLE
    _set_job = _kernel32.SetInformationJobObject
    _set_job.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    _set_job.restype = wintypes.BOOL
    _query_job = _kernel32.QueryInformationJobObject
    _query_job.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.LPVOID,
    ]
    _query_job.restype = wintypes.BOOL
    _assign_job = _kernel32.AssignProcessToJobObject
    _assign_job.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _assign_job.restype = wintypes.BOOL
    _open_process = _kernel32.OpenProcess
    _open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _open_process.restype = wintypes.HANDLE
    _close_handle = _kernel32.CloseHandle
    _close_handle.argtypes = [wintypes.HANDLE]
    _close_handle.restype = wintypes.BOOL
    _windows_directory = _kernel32.GetWindowsDirectoryW
    _windows_directory.argtypes = [wintypes.LPWSTR, wintypes.UINT]
    _windows_directory.restype = wintypes.UINT

    def _check_worker_job(limits: _Limits) -> None:
        info = _ExtendedJob()
        flags = 0x100 | 0x8 | 0x2000
        if (
            not _query_job(None, 9, ctypes.byref(info), ctypes.sizeof(info), None)
            or int(info.basic.flags) & flags != flags
            or info.basic.active_process_limit != 1
            or not 0 < info.process_memory <= limits.max_ram_bytes
        ):
            raise _Rejected("SANDBOX_ISOLATION_FAILED")

    @contextlib.contextmanager
    def _worker_job(limits: _Limits) -> Iterator[int | None]:
        job = _create_job(None, None)
        if not job:
            raise OSError("CreateJobObjectW")
        try:
            info = _ExtendedJob()
            # Process memory cap, active process cap, kill on closing the job.
            info.basic.flags = 0x100 | 0x8 | 0x2000
            info.basic.active_process_limit = 1
            info.process_memory = limits.max_ram_bytes
            if not _set_job(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
                raise OSError("SetInformationJobObject")
            yield int(job)
        finally:
            _close_handle(job)

    def _assign(job: int | None, proc: subprocess.Popen[bytes]) -> None:
        handle = _open_process(0x0100 | 0x0001, False, proc.pid)
        if not handle:
            raise OSError("OpenProcess")
        try:
            if job is None or not _assign_job(job, handle):
                raise OSError("AssignProcessToJobObject")
        finally:
            _close_handle(handle)

    def _env() -> dict[str, str]:
        path = ctypes.create_unicode_buffer(32_768)
        chars = _windows_directory(path, len(path))
        if not 0 < chars < len(path):
            raise OSError("GetWindowsDirectoryW")
        return {"SystemRoot": path.value}

    def _kill(proc: subprocess.Popen[bytes]) -> None:
        with contextlib.suppress(OSError):
            proc.kill()

else:

    def _check_worker_job(limits: _Limits) -> None:
        pass

    @contextlib.contextmanager
    def _worker_job(limits: _Limits) -> Iterator[int | None]:
        yield None

    def _assign(job: int | None, proc: subprocess.Popen[bytes]) -> None:
        pass

    def _env() -> dict[str, str]:
        return {}

    def _kill(proc: subprocess.Popen[bytes]) -> None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)


def _worker_command() -> tuple[str, ...]:
    # Windows virtualenv launchers can spawn the actual interpreter. Execute
    # the base binary directly so the one-process Job applies to the parser.
    # -S prevents arbitrary .pth execution; paths come only from this install.
    executable = (
        str(Path(sys.base_exec_prefix) / "python.exe")
        if sys.platform == "win32"
        else sys.executable
    )
    paths = sysconfig.get_paths()
    roots = list(
        dict.fromkeys(
            (str(Path(__file__).resolve().parents[2]), paths["purelib"], paths["platlib"])
        )
    )
    bootstrap = (
        f"import sys; sys.path.extend({roots!r}); "
        "from pfo.mail_guard.sandbox_worker import main; raise SystemExit(main())"
    )
    return (executable, "-I", "-B", "-S", "-c", bootstrap)


def _decode_response(raw: bytes, mime: str) -> SandboxResult:
    if len(raw) > _MAX_OUTPUT:
        return _result("SANDBOX_REJECTED", mime, reason="SANDBOX_OUTPUT_LIMIT")
    try:

        def reject_number(_: str) -> NoReturn:
            raise ValueError("Formato numérico não permitido no protocolo do sandbox.")

        result = json.loads(raw, parse_constant=reject_number, parse_float=reject_number)
        if not isinstance(result, dict) or set(result) != {
            "parse_status",
            "mime_type",
            "reason",
            "data",
        }:
            raise ValueError()
        status, out_mime, reason, data = (
            result["parse_status"],
            result["mime_type"],
            result["reason"],
            result["data"],
        )
        if (
            status not in ("PARSED", "LOCKED", "UNSUPPORTED", "SANDBOX_REJECTED")
            or _mime(out_mime) != out_mime
            or not isinstance(data, dict)
            or (status == "PARSED" and reason is not None)
            or (
                status != "PARSED"
                and (
                    data or not isinstance(reason, str) or not re.fullmatch(r"[A-Z_]{1,64}", reason)
                )
            )
        ):
            raise ValueError()
        return cast(SandboxResult, result)
    except (ValueError, PfoError, UnicodeError, RecursionError):
        return _result("SANDBOX_REJECTED", mime, reason="SANDBOX_PROTOCOL_ERROR")


def run_sandbox_parse_bytes(
    payload: bytes,
    *,
    mime_type: str,
    filename: str = "",
    pdf_password: bytes | None = None,
    timeout_seconds: int = TIMEOUT_SECONDS,
    max_ram_bytes: int = MAX_RAM_BYTES,
    max_expansion_ratio: int = MAX_EXPANSION_RATIO,
    max_uncompressed_bytes: int = MAX_UNCOMPRESSED_BYTES,
    inspect_dlp: bool = False,
) -> SandboxResult:
    """Start one child and send only an in-memory, binary-framed attachment."""
    limits = _limits(
        timeout_seconds, max_ram_bytes, max_expansion_ratio, max_uncompressed_bytes, inspect_dlp
    )
    mime, filename = _mime(mime_type), _filename(filename)
    if not isinstance(payload, bytes) or (
        pdf_password is not None
        and (not isinstance(pdf_password, bytes) or len(pdf_password) > _MAX_PASSWORD)
    ):
        raise PfoError("VALIDATION_ERROR", "Payload ou senha do sandbox inválidos.")
    if len(payload) > limits.max_uncompressed_bytes:
        return _result("SANDBOX_REJECTED", mime, reason="SANDBOX_INPUT_LIMIT")
    header = json.dumps(
        {
            "size": len(payload),
            "password_size": -1 if pdf_password is None else len(pdf_password),
            "mime": mime,
            "filename": filename,
            "timeout": limits.timeout_seconds,
            "ram": limits.max_ram_bytes,
            "ratio": limits.max_expansion_ratio,
            "expanded": limits.max_uncompressed_bytes,
            "inspect_dlp": limits.inspect_dlp,
        },
        ensure_ascii=True,
    ).encode()
    frame = b"".join((len(header).to_bytes(4, "big"), header, pdf_password or b"", payload))
    proc: subprocess.Popen[bytes] | None = None
    try:
        with _worker_job(limits) as job:
            try:
                command = _worker_command()
                proc = subprocess.Popen(
                    command,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    cwd=Path(command[0]).parent,
                    env=_env(),
                    close_fds=True,
                    start_new_session=sys.platform != "win32",
                    creationflags=0x08000000 if sys.platform == "win32" else 0,
                )
                _assign(job, proc)
                response, _ = proc.communicate(frame, timeout=limits.timeout_seconds)
            except subprocess.TimeoutExpired:
                if proc is not None:
                    _kill(proc)
                return _result("SANDBOX_REJECTED", mime, reason="SANDBOX_TIMEOUT")
            except OSError:
                if proc is not None:
                    _kill(proc)
                return _result("SANDBOX_REJECTED", mime, reason="SANDBOX_ISOLATION_FAILED")
    except OSError:
        return _result("SANDBOX_REJECTED", mime, reason="SANDBOX_ISOLATION_FAILED")
    finally:
        # On Windows the job is closed before waiting, terminating the whole job.
        if proc is not None:
            if proc.poll() is None:
                _kill(proc)
            proc.wait()
            for stream in (proc.stdin, proc.stdout):
                if stream is not None:
                    stream.close()
    if proc is None or proc.returncode != 0:
        return _result("SANDBOX_REJECTED", mime, reason="SANDBOX_WORKER_FAILURE")
    return _decode_response(response, mime)


def _load_blob(
    base_dir: str | Path,
    profile_id: str,
    blob_path: str | Path,
    limit: int,
) -> bytes:
    with open_blob_stream(base_dir, profile_id=profile_id, blob_rel_path=blob_path) as stream:
        return stream.read(limit + 1)


def run_sandbox_parse_blob(
    base_dir: str | Path,
    *,
    profile_id: str,
    blob_rel_path: str | Path,
    mime_type: str,
    filename: str = "",
    pdf_password: bytes | None = None,
    timeout_seconds: int = TIMEOUT_SECONDS,
    max_ram_bytes: int = MAX_RAM_BYTES,
    max_expansion_ratio: int = MAX_EXPANSION_RATIO,
    max_uncompressed_bytes: int = MAX_UNCOMPRESSED_BYTES,
) -> SandboxResult:
    limits = _limits(timeout_seconds, max_ram_bytes, max_expansion_ratio, max_uncompressed_bytes)
    return run_sandbox_parse_bytes(
        _load_blob(base_dir, profile_id, blob_rel_path, limits.max_uncompressed_bytes),
        mime_type=mime_type,
        filename=filename,
        pdf_password=pdf_password,
        timeout_seconds=limits.timeout_seconds,
        max_ram_bytes=limits.max_ram_bytes,
        max_expansion_ratio=limits.max_expansion_ratio,
        max_uncompressed_bytes=limits.max_uncompressed_bytes,
    )


def parse_attachment_in_sandbox(
    conn: sqlite3.Connection,
    base_dir: str | Path,
    *,
    profile_id: str,
    attachment_pk: str,
    pdf_password: bytes | None = None,
    timeout_seconds: int = TIMEOUT_SECONDS,
    max_ram_bytes: int = MAX_RAM_BYTES,
    max_expansion_ratio: int = MAX_EXPANSION_RATIO,
    max_uncompressed_bytes: int = MAX_UNCOMPRESSED_BYTES,
) -> SandboxResult:
    limits = _limits(timeout_seconds, max_ram_bytes, max_expansion_ratio, max_uncompressed_bytes)
    if profile_id not in ("PF", "PJ"):
        raise PfoError("VALIDATION_ERROR", "profile_id deve ser PF ou PJ.")
    require_active_context(conn, profile_id)
    row = conn.execute(
        """SELECT blob_rel_path, mime_type_detected, filename_sanitized, sha256, size_bytes
        FROM mail_attachments WHERE profile_id=? AND attachment_pk=?""",
        (profile_id, attachment_pk),
    ).fetchone()
    if row is None:
        raise PfoError(
            "SECURITY_ERROR",
            "Anexo indisponível no perfil autorizado.",
            details={"code": "DLP_PROFILE_BOUNDARY"},
        )
    path, mime, filename, digest, size = row
    if size > limits.max_uncompressed_bytes:
        result = _result("SANDBOX_REJECTED", mime, reason="SANDBOX_INPUT_LIMIT")
    else:
        payload = _load_blob(base_dir, profile_id, path, limits.max_uncompressed_bytes)
        if len(payload) != size or not hmac.compare_digest(
            hashlib.sha256(payload).hexdigest(), digest
        ):
            raise PfoError(
                "INTEGRITY_ERROR", "Anexo não corresponde ao blob identificado no banco."
            )
        result = run_sandbox_parse_bytes(
            payload,
            mime_type=mime,
            filename=filename,
            pdf_password=pdf_password,
            timeout_seconds=limits.timeout_seconds,
            max_ram_bytes=limits.max_ram_bytes,
            max_expansion_ratio=limits.max_expansion_ratio,
            max_uncompressed_bytes=limits.max_uncompressed_bytes,
        )
    with transaction(conn, immediate=True):
        require_active_context(conn, profile_id)
        updated = conn.execute(
            """UPDATE mail_attachments SET parse_status=?
            WHERE profile_id=? AND attachment_pk=? AND sha256=? AND blob_rel_path=?""",
            (result["parse_status"], profile_id, attachment_pk, digest, path),
        )
        if updated.rowcount != 1:
            raise PfoError("INTEGRITY_ERROR", "A referência do anexo mudou durante a leitura.")
        record_mail_audit(
            conn,
            profile_id=profile_id,
            entity_type="mail_attachment",
            entity_id=attachment_pk,
            action="SANDBOX_PARSE",
            actor="system",
            details={
                "parse_status": result["parse_status"],
                "reason": result["reason"],
                "mime_type": result["mime_type"],
            },
        )
    return result


if __name__ == "__main__":
    raise SystemExit(main())
