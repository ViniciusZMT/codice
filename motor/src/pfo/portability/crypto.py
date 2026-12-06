"""Optional AES-256-GCM + Argon2id encryption for .pfo backups (ADR-004, AUD-011)."""

from __future__ import annotations

import os
import secrets

from argon2.low_level import Type, hash_secret_raw
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from pfo.core.errors import PfoError
from pfo.portability.manifest import PFO_MAGIC

FLAG_PLAIN = 0x00
FLAG_ENCRYPTED = 0x01
SALT_LEN = 16
NONCE_LEN = 12
KEY_LEN = 32

# Argon2id parameters balanced for headless VM (< 150 ms) and strong brute-force resistance
ARGON2_TIME_COST = 2
ARGON2_MEMORY_COST = 65536  # 64 MiB
ARGON2_PARALLELISM = 2


def derive_key(passphrase: str, salt: bytes) -> bytes:
    """Derive 256-bit AES key using Argon2id."""
    if not passphrase:
        raise PfoError(
            "SECURITY_ERROR",
            "Frase-secreta vazia não permitida para backup criptografado.",
        )
    return hash_secret_raw(
        secret=passphrase.encode("utf-8"),
        salt=salt,
        time_cost=ARGON2_TIME_COST,
        memory_cost=ARGON2_MEMORY_COST,
        parallelism=ARGON2_PARALLELISM,
        hash_len=KEY_LEN,
        type=Type.ID,
    )


def resolve_passphrase(
    *,
    explicit_passphrase: str | None = None,
    stdin_passphrase: str | None = None,
) -> str | None:
    """Resolve passphrase exclusively from explicit non-CLI caller, stdin, or PFO_PASSPHRASE env."""
    if explicit_passphrase is not None:
        return explicit_passphrase
    if stdin_passphrase is not None:
        return stdin_passphrase
    env_val = os.environ.get("PFO_PASSPHRASE")
    if env_val is not None and env_val != "":
        return env_val
    return None


def assert_no_passphrase_in_payload(payload: dict[str, object]) -> None:
    """Hard security rule AUD-011: reject passphrase anywhere inside --json payload."""
    for key, val in payload.items():
        if "passphrase" in str(key).lower() or "password" in str(key).lower():
            raise PfoError(
                "SECURITY_ERROR",
                "Frase-secreta é PROIBIDA em --json ou argumentos CLI. Use --passphrase-stdin ou PFO_PASSPHRASE.",
                details={"forbidden_field": str(key)},
            )
        if isinstance(val, dict):
            assert_no_passphrase_in_payload(val)


def pack_container(inner_zip_bytes: bytes, *, encrypt: bool, passphrase: str | None) -> bytes:
    """Wrap inner archive bytes in authenticated PFO1 container (plain or AES-256-GCM)."""
    if not encrypt:
        return PFO_MAGIC + bytes([FLAG_PLAIN]) + inner_zip_bytes

    if not passphrase:
        raise PfoError(
            "SECURITY_ERROR",
            "Backup criptografado exige frase-secreta via --passphrase-stdin ou PFO_PASSPHRASE.",
        )
    salt = secrets.token_bytes(SALT_LEN)
    nonce = secrets.token_bytes(NONCE_LEN)
    header = PFO_MAGIC + bytes([FLAG_ENCRYPTED]) + salt + nonce
    key = derive_key(passphrase, salt)
    ciphertext = AESGCM(key).encrypt(nonce, inner_zip_bytes, associated_data=header)
    return header + ciphertext


def unpack_container(container_bytes: bytes, *, passphrase: str | None) -> tuple[bytes, bool]:
    """Unwrap PFO1 container and return (inner_zip_bytes, was_encrypted)."""
    if len(container_bytes) < len(PFO_MAGIC) + 1 or container_bytes[:4] != PFO_MAGIC:
        raise PfoError(
            "INTEGRITY_ERROR",
            "Arquivo .pfo inválido ou corrompido (assinatura PFO1 ausente).",
        )
    flag = container_bytes[4]
    if flag == FLAG_PLAIN:
        return container_bytes[5:], False
    if flag != FLAG_ENCRYPTED:
        raise PfoError(
            "INTEGRITY_ERROR",
            f"Flag de formato .pfo desconhecida: {flag}.",
        )
    header_len = len(PFO_MAGIC) + 1 + SALT_LEN + NONCE_LEN
    if len(container_bytes) <= header_len + 16:
        raise PfoError(
            "INTEGRITY_ERROR",
            "Arquivo .pfo criptografado truncado ou corrompido.",
        )
    if not passphrase:
        raise PfoError(
            "SECURITY_ERROR",
            "Arquivo .pfo criptografado exige frase-secreta via --passphrase-stdin ou PFO_PASSPHRASE.",
        )
    salt = container_bytes[5 : 5 + SALT_LEN]
    nonce = container_bytes[5 + SALT_LEN : header_len]
    header = container_bytes[:header_len]
    ciphertext = container_bytes[header_len:]
    key = derive_key(passphrase, salt)
    try:
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, associated_data=header)
    except InvalidTag as exc:
        raise PfoError(
            "INTEGRITY_ERROR",
            "Falha na descriptografia ou integridade do .pfo (frase-secreta incorreta ou arquivo adulterado).",
        ) from exc
    return plaintext, True
