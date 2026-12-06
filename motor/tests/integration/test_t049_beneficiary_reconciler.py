"""T-049: independent beneficiary evidence and profile isolation."""

from __future__ import annotations

import io
import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from pfo.core.audit import new_id
from pfo.core.contexts import init_system
from pfo.core.errors import PfoError
from pfo.mail_guard import (
    BeneficiaryEvaluation,
    detect_email_bank_change_attempt,
    ensure_mail_account,
    evaluate_beneficiary_three_sources,
    ingest_raw_mime_stream,
    reconcile_doc_with_bank_ref,
    upsert_local_beneficiary,
)
from pfo.storage.db import connect
from pfo.storage.migrator import apply_migrations

_ALPHA = "12ABC34501DE35"
_NUMERIC = "11222333000181"
_CPF = "11122233396"
_PIX = "payment@example.invalid"
_AMOUNT = 15_001


@pytest.fixture
def db(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, Path]]:
    with closing(connect(tmp_path / "pfo.db")) as conn:
        apply_migrations(conn)
        init_system(conn, contexts=["PF", "PJ"])
        yield conn, tmp_path


def _doc(
    db: tuple[sqlite3.Connection, Path],
    *,
    profile: str = "PF",
    kind: str = "BOLETO",
    beneficiary: str | None = _ALPHA,
    issuer: str | None = None,
    amount: int | None = _AMOUNT,
    payload: dict[str, object] | None = None,
) -> str:
    conn, folder = db
    account = ensure_mail_account(conn, profile_id=profile, email_address="owner@example.invalid")
    message = ingest_raw_mime_stream(
        conn,
        folder,
        profile_id=profile,
        account_id=account,
        stream=io.BytesIO(b"From: billing@example.invalid\r\nSubject: Fixture\r\n\r\nSynthetic."),
    )["message_pk"]
    doc_id = new_id("mdoc")
    conn.execute(
        """INSERT INTO mail_extracted_docs (
            doc_id, profile_id, message_pk, doc_type, beneficiary_cnpj, issuer_cnpj, amount_cents,
            recommended_action, payload_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'verify-payment-instrument', ?, '2026-12-04T12:00:00Z')""",
        (doc_id, profile, message, kind, beneficiary, issuer, amount, json.dumps(payload or {})),
    )
    return doc_id


def _local(
    conn: sqlite3.Connection,
    *,
    profile: str = "PF",
    tax_id: str = "12.ABC.345/01DE-35",
    pix: str | None = _PIX,
) -> str:
    return upsert_local_beneficiary(
        conn,
        profile_id=profile,
        name="Titular Sintético",
        cnpj_cpf=tax_id,
        bank_code="001",
        branch="0001",
        account_number="000013",
        pix_key=pix,
    )


def _bank(
    conn: sqlite3.Connection,
    doc_id: str,
    *,
    tax_id: str | None = "12.abc.345/01de-35",
    amount: int | None = _AMOUNT,
    profile: str = "PF",
    reference: str = "bank-reference-test-private",
) -> BeneficiaryEvaluation:
    return reconcile_doc_with_bank_ref(
        conn,
        profile_id=profile,
        doc_id=doc_id,
        bank_ref=reference,
        bank_beneficiary_cnpj=tax_id,
        bank_beneficiary_name="TITULAR SINTETICO",
        bank_amount_cents=amount,
        domain_auth="VERIFIED_PASS",
    )


def test_requires_independent_bank_evidence(db: tuple[sqlite3.Connection, Path]) -> None:
    conn, _ = db
    identity = _local(conn)
    doc_id = _doc(db)
    result = evaluate_beneficiary_three_sources(
        conn, profile_id="PF", doc_id=doc_id, domain_auth="VERIFIED_PASS"
    )
    assert result["external_confirmation"] == "BENEFICIARY_UNVERIFIED"
    assert result["promotion_blocked"] and result["beneficiary_id"] == identity
    assert "BANK_REFERENCE_NOT_FOUND" in result["reason_codes"]
    assert result["recommended_action"] == "verify-out-of-band"
    assert result["bank_ref_id"] is None


def test_confirmation_cnpj_text_and_safe_audit(db: tuple[sqlite3.Connection, Path]) -> None:
    conn, _ = db
    identity = _local(conn)
    assert _local(conn, tax_id="12abc34501de35") == identity
    doc_id = _doc(db)
    result = _bank(conn, doc_id)
    assert result["external_confirmation"] == "BANK_CONFIRMED"
    assert not result["promotion_blocked"]
    assert result["reason_codes"] == ()
    assert result["beneficiary_id"] == identity
    local = conn.execute(
        "SELECT cnpj_cpf, typeof(cnpj_cpf), bank_code, branch, account_number FROM mail_beneficiaries"
    ).fetchone()
    assert tuple(local) == (_ALPHA, "text", "001", "0001", "000013")
    row = conn.execute(
        """SELECT bank_beneficiary_cnpj, typeof(bank_beneficiary_cnpj), bank_amount_cents,
        typeof(bank_amount_cents) FROM mail_external_bank_refs WHERE bank_ref_id=?""",
        (result["bank_ref_id"],),
    ).fetchone()
    assert tuple(row) == (_ALPHA, "text", _AMOUNT, "integer")
    audit = conn.execute(
        "SELECT action, details_json FROM mail_audit_events WHERE entity_id=?",
        (doc_id,),
    ).fetchone()
    assert audit["action"] == "BENEFICIARY_RECONCILED"
    evidence = json.loads(audit["details_json"])
    assert evidence["external_confirmation"] == "BANK_CONFIRMED"
    assert not evidence["promotion_blocked"]
    for private in (_ALPHA, _PIX, "bank-reference-test-private", "SINTETICO", str(_AMOUNT)):
        assert all(
            private not in row[0]
            for row in conn.execute("SELECT details_json FROM mail_audit_events")
        )
    # Only evidence and audit are written. No doc rewrite, posting, or staging.
    assert (
        conn.execute(
            "SELECT recommended_action FROM mail_extracted_docs WHERE doc_id=?", (doc_id,)
        ).fetchone()[0]
        == "verify-payment-instrument"
    )
    assert conn.execute("SELECT count(*) FROM staging_drafts").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM transactions").fetchone()[0] == 0


@pytest.mark.parametrize(
    ("bank_id", "bank_amount", "reason"),
    [
        (_NUMERIC, _AMOUNT, "TAX_ID_MISMATCH"),
        (_ALPHA, _AMOUNT + 1, "AMOUNT_MISMATCH"),
    ],
)
def test_tc050a_bank_mismatch_blocks_even_with_verified_domain(
    db: tuple[sqlite3.Connection, Path], bank_id: str, bank_amount: int, reason: str
) -> None:
    conn, _ = db
    _local(conn)
    doc_id = _doc(db)
    result = _bank(conn, doc_id, tax_id=bank_id, amount=bank_amount)
    assert result["domain_auth"] == "VERIFIED_PASS"
    assert result["external_confirmation"] == "BENEFICIARY_MISMATCH"
    assert result["promotion_blocked"] and reason in result["reason_codes"]
    assert result["recommended_action"] == "verify-out-of-band"
    assert (
        conn.execute(
            "SELECT action FROM mail_audit_events WHERE entity_id=?", (doc_id,)
        ).fetchone()[0]
        == "BENEFICIARY_MISMATCH_BLOCKED"
    )


def test_pix_key_links_to_cpf_and_mismatch_blocks(db: tuple[sqlite3.Connection, Path]) -> None:
    conn, _ = db
    identity = _local(conn, tax_id="111.222.333-96")
    doc_id = _doc(
        db,
        kind="PIX_BRCODE",
        beneficiary=None,
        payload={"pix_key": _PIX, "merchant_name": "LABEL DE EXIBIÇÃO"},
    )
    match = _bank(conn, doc_id, tax_id=_CPF)
    assert match["external_confirmation"] == "BANK_CONFIRMED"
    assert match["beneficiary_id"] == identity

    other_id = _doc(
        db, kind="PIX_BRCODE", beneficiary=_CPF, payload={"pix_key": "new@evil.invalid"}
    )
    mismatch = _bank(conn, other_id, tax_id=_CPF)
    assert mismatch["external_confirmation"] == "BENEFICIARY_MISMATCH"
    assert mismatch["promotion_blocked"] and mismatch["reason_codes"] == ("PIX_KEY_MISMATCH",)


def test_pix_key_conflict_across_two_registered_ids(db: tuple[sqlite3.Connection, Path]) -> None:
    conn, _ = db
    _local(conn)
    _local(conn, tax_id=_CPF)
    doc_id = _doc(db, kind="PIX_BRCODE", beneficiary=None, payload={"pix_key": _PIX})
    result = _bank(conn, doc_id)
    assert result["external_confirmation"] == "BENEFICIARY_UNVERIFIED"
    assert "LOCAL_PIX_KEY_AMBIGUOUS" in result["reason_codes"]
    assert result["promotion_blocked"]


def test_bank_cannot_supply_the_missing_document_identity(
    db: tuple[sqlite3.Connection, Path],
) -> None:
    conn, _ = db
    _local(conn)
    result = _bank(conn, _doc(db, beneficiary=None))
    assert result["external_confirmation"] == "BENEFICIARY_UNVERIFIED"
    assert result["reason_codes"] == ("DOCUMENT_BENEFICIARY_UNVERIFIED",)


def test_routing_in_document_disagrees_with_local_registry(
    db: tuple[sqlite3.Connection, Path],
) -> None:
    conn, _ = db
    _local(conn)
    result = _bank(conn, _doc(db, payload={"bank_code": "001", "account_number": "000099"}))
    assert result["external_confirmation"] == "BENEFICIARY_MISMATCH"
    assert result["reason_codes"] == ("ACCOUNT_NUMBER_MISMATCH",)


def test_newest_bank_evidence_wins_without_overwriting_prior_reference(
    db: tuple[sqlite3.Connection, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, _ = db
    monkeypatch.setattr("pfo.mail_guard.reconciler.now_utc_iso", lambda: "2026-12-04T12:00:00Z")
    _local(conn)
    doc_id = _doc(db)
    assert _bank(conn, doc_id)["external_confirmation"] == "BANK_CONFIRMED"
    latest = _bank(conn, doc_id, tax_id=_NUMERIC, reference="second-bank-observation")
    lookup = evaluate_beneficiary_three_sources(conn, profile_id="PF", doc_id=doc_id)
    assert lookup["bank_ref_id"] == latest["bank_ref_id"]
    assert lookup["external_confirmation"] == "BENEFICIARY_MISMATCH"
    assert (
        conn.execute(
            "SELECT count(*) FROM mail_external_bank_refs WHERE doc_id=?", (doc_id,)
        ).fetchone()[0]
        == 2
    )


@pytest.mark.parametrize(
    ("doc_kind", "state", "blocked", "action"),
    [
        ("DTE_NOTICE", "PORTAL_VERIFY_REQUIRED", True, "verify-official-portal"),
        ("SINACOR", "NOT_APPLICABLE", False, "verify-brokerage-note"),
        ("TRIAGE_MANUAL", "NOT_APPLICABLE", False, "manual-triage"),
    ],
)
def test_other_layouts_remain_inert(
    db: tuple[sqlite3.Connection, Path], doc_kind: str, state: str, blocked: bool, action: str
) -> None:
    conn, _ = db
    result = evaluate_beneficiary_three_sources(
        conn, profile_id="PF", doc_id=_doc(db, kind=doc_kind, beneficiary=None)
    )
    assert (result["external_confirmation"], result["promotion_blocked"]) == (state, blocked)
    assert result["recommended_action"] == action


@pytest.mark.parametrize("kind", ["NFE_XML", "NFCE_XML"])
def test_fiscal_xml_recipient_is_not_payment_beneficiary(
    db: tuple[sqlite3.Connection, Path], kind: str
) -> None:
    conn, _ = db
    _local(conn)
    _local(conn, tax_id=_NUMERIC)
    doc_id = _doc(db, kind=kind, issuer=_ALPHA, beneficiary=_NUMERIC)
    assert _bank(conn, doc_id, tax_id=_NUMERIC)["external_confirmation"] == "BENEFICIARY_MISMATCH"
    assert _bank(conn, doc_id)["external_confirmation"] == "BANK_CONFIRMED"


@pytest.mark.parametrize(
    ("actor", "origin"),
    [("agent", "local_cli"), ("system", "local_cli"), ("human", "email"), ("human", "mcp")],
)
def test_email_and_nonhuman_cannot_change_or_insert_registry(
    db: tuple[sqlite3.Connection, Path], actor: str, origin: str
) -> None:
    conn, _ = db
    _local(conn)
    before = [tuple(row) for row in conn.execute("SELECT * FROM mail_beneficiaries")]
    for identity in (_ALPHA, _CPF):
        with pytest.raises(PfoError) as error:
            upsert_local_beneficiary(
                conn,
                profile_id="PF",
                name="Unauthorized update",
                cnpj_cpf=identity,
                pix_key="not-approved@example.invalid",
                actor=actor,
                origin=origin,
            )
        assert error.value.code == "SECURITY_ERROR"
        assert error.value.details["code"] == "BENEFICIARY_REGISTRY_MUTATION_BLOCKED"
        assert error.value.details["recommended_action"] == "verify-out-of-band"
    assert before == [tuple(row) for row in conn.execute("SELECT * FROM mail_beneficiaries")]
    denied = conn.execute(
        "SELECT actor, details_json FROM mail_audit_events WHERE action='BENEFICIARY_CHANGE_BLOCKED'"
    ).fetchall()
    assert len(denied) == 2
    assert all(row[0] == actor and "not-approved" not in row[1] for row in denied)


def test_bank_confirmation_not_accepting_email_or_agent_evidence(
    db: tuple[sqlite3.Connection, Path],
) -> None:
    conn, _ = db
    doc_id = _doc(db)
    for actor, origin in (("human", "email"), ("agent", "local_cli")):
        with pytest.raises(PfoError) as error:
            reconcile_doc_with_bank_ref(
                conn, profile_id="PF", doc_id=doc_id, bank_ref="replay", actor=actor, origin=origin
            )
        assert error.value.details["code"] == "BANK_EVIDENCE_MUTATION_BLOCKED"
    assert conn.execute("SELECT count(*) FROM mail_external_bank_refs").fetchone()[0] == 0


def test_pf_pj_isolate_registry_and_bank_refs(db: tuple[sqlite3.Connection, Path]) -> None:
    conn, _ = db
    _local(conn, profile="PJ")
    pf_doc = _doc(db)
    pj_doc = _doc(db, profile="PJ")
    assert _bank(conn, pj_doc, profile="PJ")["external_confirmation"] == "BANK_CONFIRMED"
    before = evaluate_beneficiary_three_sources(conn, profile_id="PF", doc_id=pf_doc)
    assert before["bank_ref_id"] is None
    after = _bank(conn, pf_doc)
    assert after["external_confirmation"] == "BENEFICIARY_UNVERIFIED"
    assert after["beneficiary_id"] is None

    for wrong_profile, doc_id in (("PJ", pf_doc), ("PF", pj_doc)):
        with pytest.raises(PfoError) as error:
            _bank(conn, doc_id, profile=wrong_profile)
        assert error.value.code == "SECURITY_ERROR"
        assert error.value.details["code"] == "DLP_PROFILE_BOUNDARY"
        with pytest.raises(PfoError, match="perfil autorizado"):
            evaluate_beneficiary_three_sources(conn, profile_id=wrong_profile, doc_id=doc_id)
    assert conn.execute("SELECT count(*) FROM mail_external_bank_refs").fetchone()[0] == 2


@pytest.mark.parametrize("value", [True, "15001", 2**63, -1, 150.01])
def test_invalid_centavos_rejected(db: tuple[sqlite3.Connection, Path], value: object) -> None:
    conn, _ = db
    with pytest.raises(PfoError, match="centavos inteiros"):
        reconcile_doc_with_bank_ref(
            conn,
            profile_id="PF",
            doc_id=_doc(db),
            bank_ref="local",
            bank_amount_cents=value,
        )
    assert conn.execute("SELECT count(*) FROM mail_external_bank_refs").fetchone()[0] == 0


@pytest.mark.parametrize("tax_id", ["111.222.333-95", "12.ABC.345/01DE-34", "000.000.000-00", 123])
def test_invalid_tax_id_is_not_persisted(
    db: tuple[sqlite3.Connection, Path], tax_id: str | int
) -> None:
    conn, _ = db
    with pytest.raises(PfoError, match="CPF ou CNPJ válido"):
        _local(conn, tax_id=tax_id)
    doc_id = _doc(db)
    with pytest.raises(PfoError, match="CPF ou CNPJ válido"):
        _bank(conn, doc_id, tax_id=tax_id)
    assert conn.execute("SELECT count(*) FROM mail_beneficiaries").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM mail_external_bank_refs").fetchone()[0] == 0


@pytest.mark.parametrize(
    ("identity", "amount", "reason"),
    [(None, _AMOUNT, "BANK_BENEFICIARY_UNVERIFIED"), (_ALPHA, None, "AMOUNT_UNVERIFIED")],
)
def test_reference_and_name_alone_do_not_confirm_a_title(
    db: tuple[sqlite3.Connection, Path], identity: str | None, amount: int | None, reason: str
) -> None:
    conn, _ = db
    _local(conn)
    result = _bank(conn, _doc(db), tax_id=identity, amount=amount)
    assert result["external_confirmation"] == "BENEFICIARY_UNVERIFIED"
    assert result["promotion_blocked"] and reason in result["reason_codes"]


def test_bank_change_detector_is_advisory() -> None:
    assert detect_email_bank_change_attempt("Favor atualizar os dados bancários da cobrança.")
    assert detect_email_bank_change_attempt("Foi enviada a\nNOVA CHAVE PIX.")
    assert detect_email_bank_change_attempt("A conta bancária mudou.")
    assert detect_email_bank_change_attempt("Utilize os dados do novo beneficiário.")
    assert not detect_email_bank_change_attempt("Segue o boleto. CPF e chave Pix para conferência.")
    assert not detect_email_bank_change_attempt("Atualizamos a data de vencimento.")


def test_bank_reference_rolls_back_if_audit_fails(
    db: tuple[sqlite3.Connection, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, _ = db
    _local(conn)
    doc_id = _doc(db)

    def reject_audit(*args: object, **kwargs: object) -> str:
        raise PfoError("INTEGRITY_ERROR", "Falha sintética de auditoria.")

    monkeypatch.setattr("pfo.mail_guard.reconciler.record_mail_audit", reject_audit)
    with pytest.raises(PfoError, match="Falha sintética"):
        _bank(conn, doc_id)
    assert conn.execute("SELECT count(*) FROM mail_external_bank_refs").fetchone()[0] == 0
