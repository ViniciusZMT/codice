"""Manifest schema and integrity helpers for portable .pfo archives (FR-003, FR-005, BR-009)."""

from __future__ import annotations

import hashlib
from typing import Literal

from pydantic import BaseModel, Field

from pfo import __version__
from pfo.storage.migrator import SCHEMA_VERSION

PFO_FORMAT_VERSION = "1.0"
PFO_MAGIC = b"PFO1"


class PfoManifest(BaseModel):
    format_version: Literal["1.0"] = "1.0"
    schema_version: str = SCHEMA_VERSION
    app_version: str = __version__
    created_at: str
    db_sha256: str
    db_size_bytes: int
    encrypted: bool
    unencrypted_consent: bool = False
    row_counts: dict[str, int] = Field(default_factory=dict)
    excluded_secrets: list[str] = Field(
        default_factory=lambda: [
            "plugin_api_keys",
            "passphrase",
            "mail_blobs",
            "mail_sync_cursors",
            "mail_raw_bodies",
        ]
    )


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
