"""Integration tests for T-018: Agenda Core & Idempotent Calendar Reconciler (TC-014, FR-028..FR-030, BR-022..BR-024, AC-028..AC-030, NFR-013..NFR-015)."""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from pfo.agenda import (
    compute_sync_hash,
    create_event,
    delete_event,
    detect_conflicts,
    get_event,
    list_events,
    mark_events_synced,
    reconcile_calendar,
    update_event,
)
from pfo.core.audit import list_audit
from pfo.core.contexts import init_system
from pfo.core.errors import PfoError
from pfo.portability.exporter import export_pfo_archive
from pfo.portability.importer import restore_pfo_archive
from pfo.storage.db import connect
from pfo.storage.migrator import apply_migrations


def _setup_db(
    db_path: Path,
    *,
    contexts: list[str] | None = None,
    timezone: str = "America/Sao_Paulo",
) -> sqlite3.Connection:
    conn = connect(db_path)
    apply_migrations(conn)
    init_system(
        conn,
        contexts=contexts if contexts is not None else ["PF", "PJ"],
        timezone=timezone,
    )
    return conn


@pytest.mark.integration
def test_tc014_backup_reset_restore_reconcile_zero_duplicates(tmp_path: Path) -> None:
    """TC-014 (FR-029, BR-022, NFR-013): 5 eventos -> backup .pfo -> reset VM -> restore -> reconcile = 0 duplicados."""
    src_db = tmp_path / "vm_original" / "pfo.db"
    conn = _setup_db(src_db, contexts=["PF", "PJ"], timezone="America/Sao_Paulo")
    external_snapshot: list[dict[str, Any]] = []
    mappings: list[dict[str, str]] = []

    try:
        specs = [
            (
                "PF",
                "Consulta Odontológica",
                "2026-12-10T09:00:00",
                "2026-12-10T10:00:00",
                "Clínica",
            ),
            ("PJ", "Daily Engenharia", "2026-12-10T11:00:00", "2026-12-10T11:30:00", "Meet"),
            ("PF", "Academia Treino A", "2026-12-11T07:00:00", "2026-12-11T08:00:00", "SmartFit"),
            (
                "PJ",
                "Revisão Contrato PJ",
                "2026-12-11T14:00:00",
                "2026-12-11T15:30:00",
                "Escritório",
            ),
            ("PF", "Jantar Família", "2026-12-12T20:00:00", "2026-12-12T22:00:00", "Casa"),
        ]
        for idx, (ctx, title, start_local, end_local, loc) in enumerate(specs, start=1):
            ev = create_event(
                conn,
                context_id=ctx,
                title=title,
                start_at=start_local,
                end_at=end_local,
                location=loc,
                description=f"Pauta {idx}",
            )
            ext_id = f"gcal_evt_{idx:03d}"
            mappings.append(
                {
                    "event_id": ev["id"],
                    "external_calendar_id": "primary",
                    "external_event_id": ext_id,
                }
            )
            external_snapshot.append(
                {
                    "external_calendar_id": "primary",
                    "external_event_id": ext_id,
                    "title": title,
                    "start_at": ev["start_at"],
                    "end_at": ev["end_at"],
                    "timezone": "America/Sao_Paulo",
                    "location": loc,
                    "description": f"Pauta {idx}",
                    "attendees": [],
                }
            )

        sync_res = mark_events_synced(conn, mappings)
        assert sync_res["updated_count"] == 5

        backup_path = src_db.parent / "backups" / "tc014.pfo"
        export_data, _ = export_pfo_archive(
            conn,
            output_path=backup_path,
            encrypt=True,
            passphrase="ChaveForteTC014!2026",
        )
        assert export_data["row_counts"]["calendar_events"] == 5
    finally:
        conn.close()

    # Simulate clean VM reset into a fresh directory and restore .pfo snapshot
    restored_db = tmp_path / "vm_reset" / "pfo.db"
    local_backups = restored_db.parent / "backups"
    local_backups.mkdir(parents=True)
    local_archive = Path(shutil.copy2(backup_path, local_backups))
    restore_data, _ = restore_pfo_archive(
        target_db_path=restored_db,
        input_path=local_archive,
        passphrase="ChaveForteTC014!2026",
    )
    assert restore_data["restored"] is True

    conn_restored = connect(restored_db)
    try:
        # First reconciliation after reset: 0 duplicates, 0 creations, 0 updates, 0 orphans
        rec1 = reconcile_calendar(
            conn_restored,
            external_events=external_snapshot,
            external_calendar_id="primary",
        )
        assert rec1["synchronized_count"] == 5
        assert rec1["to_create_external"] == []
        assert rec1["to_update_external"] == []
        assert rec1["to_delete_external"] == []
        assert rec1["conflicts"] == []
        assert rec1["orphans"] == []

        # Second reconciliation is strictly idempotent
        rec2 = reconcile_calendar(
            conn_restored,
            external_events=external_snapshot,
            external_calendar_id="primary",
        )
        assert rec2["synchronized_count"] == 5
        assert rec2["to_create_external"] == []
        assert rec2["to_update_external"] == []
        assert rec2["orphans"] == []

        listed = list_events(conn_restored)
        assert listed["count"] == 5
        assert all(ev["sync_status"] == "SINCRONIZADO" for ev in listed["events"])
        assert all(ev["last_synced_at"] is not None for ev in listed["events"])
    finally:
        conn_restored.close()


@pytest.mark.integration
def test_nfr014_timezone_precision_zero_drift_and_validations(tmp_path: Path) -> None:
    """NFR-014, BR-023, AC-028: Fuso IANA explícito com 0 minutos de desvio; rejeita datas inválidas e contexto inativo."""
    db_path = tmp_path / "tz.db"
    conn = _setup_db(db_path, contexts=["PF"], timezone="America/Sao_Paulo")
    try:
        # Empty agenda state handled cleanly (AC-028)
        empty = list_events(conn, context_id="PF")
        assert empty["count"] == 0
        assert empty["events"] == []
        assert empty["timezone"] == "America/Sao_Paulo"

        # Create event in America/Sao_Paulo (-03:00): 09:30 local == 12:30Z UTC
        ev = create_event(
            conn,
            context_id="PF",
            title="Reunião Matinal",
            start_at="2026-12-15T09:30:00",
            end_at="2026-12-15T10:45:00",
            location="Sala 1",
        )
        assert ev["timezone"] == "America/Sao_Paulo"
        assert ev["start_at"] == "2026-12-15T12:30:00Z"
        assert ev["end_at"] == "2026-12-15T13:45:00Z"
        assert ev["start_at_local"] == "2026-12-15T09:30:00-03:00"
        assert ev["end_at_local"] == "2026-12-15T10:45:00-03:00"

        fetched = get_event(conn, ev["id"])
        assert fetched["start_at_local"] == "2026-12-15T09:30:00-03:00"
        assert fetched["end_at_local"] == "2026-12-15T10:45:00-03:00"

        # Explicit per-event IANA timezone (America/Cuiaba = -04:00)
        ev_cuiaba = create_event(
            conn,
            context_id="PF",
            title="Voo Cuiabá",
            start_at="2026-12-16T14:00:00",
            end_at="2026-12-16T15:30:00",
            timezone="America/Cuiaba",
        )
        assert ev_cuiaba["start_at"] == "2026-12-16T18:00:00Z"
        assert ev_cuiaba["end_at"] == "2026-12-16T19:30:00Z"
        assert ev_cuiaba["start_at_local"] == "2026-12-16T14:00:00-04:00"
        assert ev_cuiaba["end_at_local"] == "2026-12-16T15:30:00-04:00"

        # Reject end_at <= start_at
        with pytest.raises(PfoError) as exc_end:
            create_event(
                conn,
                context_id="PF",
                title="Horário Inválido",
                start_at="2026-12-15T15:00:00",
                end_at="2026-12-15T15:00:00",
            )
        assert exc_end.value.code == "VALIDATION_ERROR"

        # Reject invalid IANA timezone
        with pytest.raises(PfoError) as exc_tz:
            create_event(
                conn,
                context_id="PF",
                title="Fuso Inválido",
                start_at="2026-12-15T15:00:00",
                end_at="2026-12-15T16:00:00",
                timezone="Mars/Olympus_Mons",
            )
        assert exc_tz.value.code == "VALIDATION_ERROR"

        # Reject inactive context PJ (BR-001, BR-011)
        with pytest.raises(PfoError) as exc_ctx:
            create_event(
                conn,
                context_id="PJ",
                title="Evento PJ Bloqueado",
                start_at="2026-12-15T16:00:00",
                end_at="2026-12-15T17:00:00",
            )
        assert exc_ctx.value.code == "CONTEXT_INACTIVE"

        # Deterministic sync_hash check regardless of attendee ordering
        h1 = compute_sync_hash(
            "Sync",
            "2026-12-15T12:30:00Z",
            "2026-12-15T13:30:00Z",
            "America/Sao_Paulo",
            "Sala",
            "Desc",
            ["b@example.com", "a@example.com"],
        )
        h2 = compute_sync_hash(
            "Sync",
            "2026-12-15T12:30:00Z",
            "2026-12-15T13:30:00Z",
            "America/Sao_Paulo",
            "Sala",
            "Desc",
            ["a@example.com", "b@example.com"],
        )
        assert h1 == h2 and len(h1) == 64
    finally:
        conn.close()


@pytest.mark.integration
def test_nfr015_offline_mode_pending_sync_and_reconnect(tmp_path: Path) -> None:
    """NFR-015, AC-029: Criação offline grava PENDENTE_SYNC e reconcilia ao reconectar."""
    db_path = tmp_path / "offline.db"
    conn = _setup_db(db_path, contexts=["PF", "PJ"], timezone="America/Sao_Paulo")
    try:
        ev = create_event(
            conn,
            context_id="PJ",
            title="Alinhamento Offline",
            start_at="2026-12-18T10:00:00",
            end_at="2026-12-18T11:00:00",
            connector_available=False,
        )
        assert ev["sync_status"] == "PENDENTE_SYNC"
        assert ev["last_synced_at"] is None
        assert ev["external_event_id"] is None

        # Reconnect: external calendar doesn't have the event yet -> to_create_external
        rec_before = reconcile_calendar(conn, external_events=[], external_calendar_id="primary")
        assert len(rec_before["to_create_external"]) == 1
        assert rec_before["to_create_external"][0]["id"] == ev["id"]

        # Connector pushes to external calendar and persists mapping
        mark_events_synced(
            conn,
            [
                {
                    "event_id": ev["id"],
                    "external_calendar_id": "primary",
                    "external_event_id": "ext_offline_001",
                }
            ],
        )
        synced = get_event(conn, ev["id"])
        assert synced["sync_status"] == "SINCRONIZADO"
        assert synced["last_synced_at"] is not None
        assert synced["external_event_id"] == "ext_offline_001"

        # Subsequent reconcile confirms synced with 0 pending actions
        rec_after = reconcile_calendar(
            conn,
            external_events=[
                {
                    "external_calendar_id": "primary",
                    "external_event_id": "ext_offline_001",
                    "title": "Alinhamento Offline",
                    "start_at": synced["start_at"],
                    "end_at": synced["end_at"],
                    "timezone": "America/Sao_Paulo",
                }
            ],
            external_calendar_id="primary",
        )
        assert rec_after["synchronized_count"] == 1
        assert rec_after["to_create_external"] == []
        assert rec_after["to_update_external"] == []
        assert rec_after["orphans"] == []
    finally:
        conn.close()


@pytest.mark.integration
def test_br024_schedule_conflict_and_external_attendees_confirmation(tmp_path: Path) -> None:
    """BR-024, FR-030, AC-030: Conflito retorna SCHEDULE_CONFLICT com confirm_token; participantes externos exigem confirm_token na criação, edição e exclusão."""
    db_path = tmp_path / "locks.db"
    conn = _setup_db(db_path, contexts=["PF", "PJ"], timezone="America/Sao_Paulo")
    try:
        base = create_event(
            conn,
            context_id="PF",
            title="Consulta Médica",
            start_at="2026-12-20T14:00:00",
            end_at="2026-12-20T15:00:00",
        )
        # Adjacent event [15:00, 16:00) does NOT conflict with [14:00, 15:00)
        assert (
            detect_conflicts(
                conn,
                start_at_utc="2026-12-20T18:00:00Z",
                end_at_utc="2026-12-20T19:00:00Z",
            )
            == []
        )

        # Overlapping event without confirm_token -> SCHEDULE_CONFLICT with confirm_token
        with pytest.raises(PfoError) as exc_conf:
            create_event(
                conn,
                context_id="PJ",
                title="Reunião Sobreposta",
                start_at="2026-12-20T14:30:00",
                end_at="2026-12-20T15:30:00",
            )
        assert exc_conf.value.code == "SCHEDULE_CONFLICT"
        conflict_token = exc_conf.value.details["confirm_token"]
        assert isinstance(conflict_token, str) and conflict_token.startswith("cnf_")
        assert len(exc_conf.value.details["conflicts"]) == 1
        assert exc_conf.value.details["conflicts"][0]["id"] == base["id"]
        assert list_events(conn)["count"] == 1  # Not persisted before confirmation

        # Retry with valid confirm_token -> succeeds
        overlapped = create_event(
            conn,
            context_id="PJ",
            title="Reunião Sobreposta",
            start_at="2026-12-20T14:30:00",
            end_at="2026-12-20T15:30:00",
            confirm_token=conflict_token,
        )
        assert overlapped["title"] == "Reunião Sobreposta"
        assert list_events(conn)["count"] == 2

        # Single-use token cannot be replayed
        with pytest.raises(PfoError) as exc_replay:
            create_event(
                conn,
                context_id="PJ",
                title="Reunião Sobreposta",
                start_at="2026-12-20T14:30:00",
                end_at="2026-12-20T15:30:00",
                confirm_token=conflict_token,
            )
        assert exc_replay.value.code == "CONFIRMATION_REQUIRED"

        # External attendees on create require confirm_token (CONFIRMATION_REQUIRED)
        with pytest.raises(PfoError) as exc_att:
            create_event(
                conn,
                context_id="PJ",
                title="Proposta Comercial",
                start_at="2026-12-21T10:00:00",
                end_at="2026-12-21T11:00:00",
                attendees=["cliente@empresa.com"],
            )
        assert exc_att.value.code == "CONFIRMATION_REQUIRED"
        att_create_token = exc_att.value.details["confirm_token"]
        assert list_events(conn)["count"] == 2

        meeting = create_event(
            conn,
            context_id="PJ",
            title="Proposta Comercial",
            start_at="2026-12-21T10:00:00",
            end_at="2026-12-21T11:00:00",
            attendees=["cliente@empresa.com"],
            confirm_token=att_create_token,
        )
        assert meeting["attendees"] == ["cliente@empresa.com"]
        assert meeting["has_external_attendees"] is True

        # Updating event with external attendees requires confirm_token
        with pytest.raises(PfoError) as exc_upd:
            update_event(
                conn,
                event_id=meeting["id"],
                title="Proposta Comercial v2",
            )
        assert exc_upd.value.code == "CONFIRMATION_REQUIRED"
        upd_token = exc_upd.value.details["confirm_token"]

        updated = update_event(
            conn,
            event_id=meeting["id"],
            title="Proposta Comercial v2",
            confirm_token=upd_token,
        )
        assert updated["title"] == "Proposta Comercial v2"
        assert updated["sync_status"] == "PENDENTE_SYNC"

        # Deleting event with external attendees requires confirm_token
        with pytest.raises(PfoError) as exc_del:
            delete_event(conn, event_id=meeting["id"])
        assert exc_del.value.code == "CONFIRMATION_REQUIRED"
        del_token = exc_del.value.details["confirm_token"]

        # Still active before confirmation
        assert get_event(conn, meeting["id"])["id"] == meeting["id"]

        deleted = delete_event(conn, event_id=meeting["id"], confirm_token=del_token)
        assert deleted["deleted"] is True

        with pytest.raises(PfoError) as exc_nf:
            get_event(conn, meeting["id"])
        assert exc_nf.value.code == "NOT_FOUND"

        audits = list_audit(conn, entity_type="calendar_events", entity_id=meeting["id"])
        actions = {a["action"] for a in audits}
        assert {"CREATE", "UPDATE", "SOFT_DELETE"}.issubset(actions)
    finally:
        conn.close()


@pytest.mark.integration
def test_reconcile_updates_deletes_conflicts_orphans_and_linking(tmp_path: Path) -> None:
    """BR-022, FR-029: Testa to_update_external, conflicts, to_delete_external, orphans e vínculo por local_event_id."""
    db_path = tmp_path / "reconcile_branches.db"
    conn = _setup_db(db_path, contexts=["PF", "PJ"], timezone="America/Sao_Paulo")
    try:
        # 1. Event edited locally after sync -> to_update_external
        ev_upd = create_event(
            conn,
            context_id="PF",
            title="Dentista Original",
            start_at="2026-12-22T09:00:00",
            end_at="2026-12-22T10:00:00",
        )
        mark_events_synced(
            conn,
            [
                {
                    "event_id": ev_upd["id"],
                    "external_calendar_id": "primary",
                    "external_event_id": "ext_upd",
                }
            ],
        )
        old_hash_upd = ev_upd["sync_hash"]
        update_event(conn, event_id=ev_upd["id"], title="Dentista Remarcado")

        # 2. Event edited on BOTH sides -> conflicts
        ev_conf = create_event(
            conn,
            context_id="PJ",
            title="Board Meeting",
            start_at="2026-12-22T11:00:00",
            end_at="2026-12-22T12:00:00",
        )
        mark_events_synced(
            conn,
            [
                {
                    "event_id": ev_conf["id"],
                    "external_calendar_id": "primary",
                    "external_event_id": "ext_conf",
                }
            ],
        )
        update_event(conn, event_id=ev_conf["id"], title="Board Meeting Local Edit")

        # 3. Soft-deleted local event still in external calendar -> to_delete_external
        ev_del = create_event(
            conn,
            context_id="PF",
            title="Evento Cancelado",
            start_at="2026-12-22T14:00:00",
            end_at="2026-12-22T15:00:00",
        )
        mark_events_synced(
            conn,
            [
                {
                    "event_id": ev_del["id"],
                    "external_calendar_id": "primary",
                    "external_event_id": "ext_del",
                }
            ],
        )
        delete_event(conn, event_id=ev_del["id"])

        # 4. Local event linked dynamically via local_event_id -> SINCRONIZADO
        ev_link = create_event(
            conn,
            context_id="PF",
            title="Vincular por ID",
            start_at="2026-12-22T16:00:00",
            end_at="2026-12-22T17:00:00",
        )

        # 5. Local-only event absent externally -> to_create_external
        ev_new = create_event(
            conn,
            context_id="PF",
            title="Novo Local",
            start_at="2026-12-22T18:00:00",
            end_at="2026-12-22T19:00:00",
        )

        rec = reconcile_calendar(
            conn,
            external_calendar_id="primary",
            external_events=[
                {
                    "external_event_id": "ext_upd",
                    "title": "Dentista Original",
                    "start_at": ev_upd["start_at"],
                    "end_at": ev_upd["end_at"],
                    "sync_hash": old_hash_upd,
                },
                {
                    "external_event_id": "ext_conf",
                    "title": "Board Meeting Mobile Edit",
                    "start_at": ev_conf["start_at"],
                    "end_at": ev_conf["end_at"],
                    "updated_at": "2099-01-01T00:00:00Z",
                },
                {
                    "external_event_id": "ext_del",
                    "title": "Evento Cancelado",
                    "start_at": ev_del["start_at"],
                    "end_at": ev_del["end_at"],
                    "sync_hash": ev_del["sync_hash"],
                },
                {
                    "external_event_id": "ext_link",
                    "local_event_id": ev_link["id"],
                    "title": "Vincular por ID",
                    "start_at": ev_link["start_at"],
                    "end_at": ev_link["end_at"],
                    "timezone": "America/Sao_Paulo",
                },
                {
                    "external_event_id": "ext_orphan",
                    "title": "Criado no Celular",
                    "start_at": "2026-12-23T10:00:00",
                    "end_at": "2026-12-23T11:00:00",
                    "timezone": "America/Sao_Paulo",
                },
            ],
        )

        assert rec["synchronized_ids"] == [ev_link["id"]]
        assert [item["event_id"] for item in rec["to_update_external"]] == [ev_upd["id"]]
        assert [item["event_id"] for item in rec["conflicts"]] == [ev_conf["id"]]
        assert [item["event_id"] for item in rec["to_delete_external"]] == [ev_del["id"]]
        assert [item["id"] for item in rec["to_create_external"]] == [ev_new["id"]]
        assert [item["external_event_id"] for item in rec["orphans"]] == ["ext_orphan"]

        linked_after = get_event(conn, ev_link["id"])
        assert linked_after["external_calendar_id"] == "primary"
        assert linked_after["external_event_id"] == "ext_link"
        assert linked_after["sync_status"] == "SINCRONIZADO"
    finally:
        conn.close()
