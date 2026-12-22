"""All database access. Every write that a retried worker could repeat is idempotent."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4, uuid5

from sqlalchemy import event, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from clustertriage.core.state import OPEN_ACTIONS, State, check_transition
from clustertriage.db.models import (
    ActionRow,
    ApprovalRow,
    AuditRow,
    Base,
    DiagnosisRow,
    EvalResultRow,
    EvalRunRow,
    EvidenceRow,
    IncidentRow,
    KbDocumentRow,
    LlmResponseRow,
    StepRow,
    ToolCallRow,
    now,
)
from clustertriage.observability.logging import log
from clustertriage.schemas import _CONTROL, ActionProposal, Evidence, IncidentIn


def database_url() -> str:
    return os.environ.get("DATABASE_URL", "sqlite+aiosqlite:///clustertriage.db")


EARLIER_CANDIDATES = 20


async def _stored_before_0_3_1(s: AsyncSession, incident: IncidentIn, raw_key: str | None) -> IncidentRow | None:
    """The same event, stored by a version before 0.3.1.

    0.3.1 made fingerprints and Idempotency-Keys differently (the cluster, a Slurm job's end time, keys
    per caller), so an alert still firing during the upgrade, or a retry, would not match its incident.
    Such rows are told apart by their payload, which has no ``cluster`` field. They match when every
    field they have agrees, so a requeued job, with a new end time, is still a new incident."""
    if raw_key:
        rows = list(await s.scalars(select(IncidentRow).where(IncidentRow.idempotency_key == raw_key)))
    else:
        rows = list(
            await s.scalars(
                select(IncidentRow)
                .where(IncidentRow.source == incident.source, IncidentRow.external_ref == incident.external_ref)
                .order_by(IncidentRow.created_at.desc())
                .limit(EARLIER_CANDIDATES)
            )
        )
    new = incident.model_dump(mode="json")
    for row in rows:
        old = row.payload_json or {}
        if "cluster" in old:  # stored by 0.3.1 or later: its fingerprint already says
            continue
        if all(value is None or _same(name, value, new.get(name)) for name, value in old.items()):
            return row
    return None


def _same(name: str, old: Any, new: Any) -> bool:
    if name == "title" and isinstance(old, str) and isinstance(new, str):
        return _CONTROL.sub(" ", old).strip().lower() == new.strip().lower()
    return bool(old == new)


class IdempotencyConflict(ValueError):
    """A retry must send the same body as the first request."""


class StaleWorker(RuntimeError):
    """Another worker moved this incident on; the current one must stop without writing."""


class Conflict(RuntimeError):
    """The requested change does not fit the row's current status."""


def payload_hash(payload: Any) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


class Store:
    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine
        self.session = async_sessionmaker(engine, expire_on_commit=False)

    @classmethod
    def from_url(cls, url: str | None = None) -> Store:
        engine = create_async_engine(url or database_url(), pool_pre_ping=True)
        if engine.dialect.name == "sqlite":
            _configure_sqlite(engine)
        return cls(engine)

    @classmethod
    @asynccontextmanager
    async def temporary(cls) -> AsyncIterator[Store]:
        """A throwaway SQLite file. Not ``:memory:``, which would put every concurrent session in
        one shared transaction, where one task's rollback undoes another task's writes."""
        with tempfile.TemporaryDirectory(prefix="clustertriage-", ignore_cleanup_errors=True) as folder:
            store = cls.from_url(f"sqlite+aiosqlite:///{Path(folder).as_posix()}/scratch.db")
            await store.create_all()
            try:
                yield store
            finally:
                await store.close()

    async def create_all(self) -> None:
        """For SQLite only. Postgres schemas come from Alembic."""
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    async def ping(self) -> None:
        async with self.engine.connect() as conn:
            await conn.execute(select(1))

    async def close(self) -> None:
        await self.engine.dispose()

    # ------------------------------------------------------------------ incidents
    async def create_incident(
        self,
        incident: IncidentIn,
        idempotency_key: str | None = None,
        traceparent: str | None = None,
        incident_id: UUID | None = None,
        unscoped_key: str | None = None,
    ) -> tuple[IncidentRow, bool]:
        """``unscoped_key`` is the caller's Idempotency-Key as sent, which is how 0.3.0 stored it."""
        fingerprint = incident.fingerprint()
        key = idempotency_key or f"{incident.source}:{incident.external_ref}:{fingerprint}"
        row = IncidentRow(
            id=incident_id or uuid4(),
            idempotency_key=key,
            source=incident.source,
            external_ref=incident.external_ref,
            fingerprint=fingerprint,
            title=incident.title,
            severity=incident.severity,
            status=State.RECEIVED,
            payload_json=incident.model_dump(mode="json"),
            traceparent=traceparent,
        )
        async with self.session() as s:
            if await s.scalar(select(IncidentRow.id).where(IncidentRow.idempotency_key == key)) is None:
                earlier = await _stored_before_0_3_1(s, incident, unscoped_key if idempotency_key else None)
                if earlier is not None:
                    log.info("duplicate_of_earlier_version", incident_id=str(earlier.id), source=incident.source)
                    return earlier, False
            s.add(row)
            try:
                await s.commit()
                return row, True
            except IntegrityError:
                await s.rollback()
                existing = await s.scalar(select(IncidentRow).where(IncidentRow.idempotency_key == key))
                if existing is None:
                    raise
                if idempotency_key and existing.payload_json != row.payload_json:
                    raise IdempotencyConflict(
                        "this Idempotency-Key was already used for a different incident"
                    ) from None
                return existing, False

    async def get_incident(self, incident_id: UUID) -> IncidentRow | None:
        async with self.session() as s:
            return await s.get(IncidentRow, incident_id)

    async def list_incidents(self, status: str | None = None, limit: int = 100) -> Sequence[IncidentRow]:
        query = select(IncidentRow).order_by(IncidentRow.created_at.desc()).limit(limit)
        if status:
            query = query.where(IncidentRow.status == status)
        async with self.session() as s:
            return (await s.scalars(query)).all()

    async def status_counts(self) -> dict[str, int]:
        async with self.session() as s:
            rows = await s.execute(select(IncidentRow.status, func.count()).group_by(IncidentRow.status))
            return {row[0]: int(row[1]) for row in rows.all()}

    async def checkpoint(
        self,
        incident_id: UUID,
        version: int,
        current: State,
        target: State,
        context: dict[str, Any],
        config_hash: str | None = None,
    ) -> int:
        """Persist a transition. ``version`` fences out a worker that lost its claim."""
        if target != current:
            check_transition(current, target)
        values: dict[str, Any] = {
            "status": target,
            "checkpoint_json": context,
            "version": version + 1,
            "updated_at": now(),
        }
        if config_hash:
            values["run_config_hash"] = config_hash
        if target == State.CLOSED:
            values["closed_at"] = now()
        async with self.session() as s:
            result = await s.execute(
                update(IncidentRow)
                .where(IncidentRow.id == incident_id, IncidentRow.version == version)
                .values(**values)
                .returning(IncidentRow.id)
            )
            if result.scalar_one_or_none() is None:
                await s.rollback()
                raise StaleWorker(f"incident {incident_id} is past version {version}")
            await s.commit()
        return version + 1

    async def move(self, incident_id: UUID, target: State) -> None:
        """A human- or executor-driven transition, outside the worker loop."""
        row = await self.get_incident(incident_id)
        if row is None:
            raise Conflict("no such incident")
        await self.checkpoint(incident_id, row.version, State(row.status), target, dict(row.checkpoint_json or {}))

    async def unsettled_incidents(self, older_than_s: float) -> Sequence[UUID]:
        """Incidents still waiting on actions although none is open: a lost race between a person
        and the executor, both of whom saw the other's action as still open."""
        cutoff = now() - timedelta(seconds=older_than_s)
        open_action = select(ActionRow.id).where(
            ActionRow.incident_id == IncidentRow.id, ActionRow.status.in_(OPEN_ACTIONS)
        )
        query = select(IncidentRow.id).where(
            IncidentRow.status.in_([State.AWAITING_APPROVAL, State.EXECUTING]),
            IncidentRow.updated_at < cutoff,
            ~open_action.exists(),
        )
        async with self.session() as s:
            return (await s.scalars(query)).all()

    async def stuck_incidents(self, states: Sequence[str], older_than_s: float) -> Sequence[UUID]:
        cutoff = now() - timedelta(seconds=older_than_s)
        query = select(IncidentRow.id).where(IncidentRow.status.in_(states), IncidentRow.updated_at < cutoff)
        async with self.session() as s:
            return (await s.scalars(query)).all()

    # ----------------------------------------------------------------- step records
    async def get_step(self, step_id: UUID) -> StepRow | None:
        async with self.session() as s:
            return await s.get(StepRow, step_id)

    async def save_step(
        self, step: StepRow, tool_calls: Sequence[ToolCallRow] = (), evidence: Sequence[Evidence] = ()
    ) -> None:
        async with self.session() as s:
            await s.merge(step)
            await s.flush()
            for call in tool_calls:
                await s.merge(call)
            for e in evidence:
                row = EvidenceRow(
                    id=e.id,
                    incident_id=step.incident_id,
                    alias=e.alias,
                    kind=e.kind,
                    source_ref=e.ref,
                    excerpt=e.excerpt,
                    hash=e.hash,
                )
                await s.merge(row)
            await s.commit()

    async def save_diagnosis(self, row: DiagnosisRow) -> None:
        async with self.session() as s:
            await s.merge(row)
            await s.commit()

    async def set_verdict(self, diagnosis_id: UUID, verdict: str) -> None:
        async with self.session() as s:
            query = update(DiagnosisRow).where(DiagnosisRow.id == diagnosis_id).values(verdict=verdict)
            await s.execute(query)
            await s.commit()

    async def timeline(self, incident_id: UUID) -> dict[str, Any]:
        steps_q = select(StepRow).where(StepRow.incident_id == incident_id).order_by(StepRow.started_at)
        calls_q = (
            select(ToolCallRow)
            .join(StepRow, StepRow.id == ToolCallRow.step_id)
            .where(StepRow.incident_id == incident_id)
            .order_by(ToolCallRow.seq)
        )
        evidence_q = select(EvidenceRow).where(EvidenceRow.incident_id == incident_id).order_by(EvidenceRow.alias)
        diagnoses_q = (
            select(DiagnosisRow).where(DiagnosisRow.incident_id == incident_id).order_by(DiagnosisRow.round)
        )
        async with self.session() as s:
            steps = (await s.scalars(steps_q)).all()
            calls = (await s.scalars(calls_q)).all()
            evidence = (await s.scalars(evidence_q)).all()
            diagnoses = (await s.scalars(diagnoses_q)).all()
        return {
            "steps": [
                plain(step) | {"tool_calls": [plain(c) for c in calls if c.step_id == step.id]} for step in steps
            ],
            "evidence": [plain(e) for e in evidence],
            "diagnoses": [plain(d) for d in diagnoses],
        }

    # --------------------------------------------------------------------- actions
    async def save_proposals(
        self, incident_id: UUID, proposals: Sequence[ActionProposal], approvals_needed: dict[str, int]
    ) -> list[ActionRow]:
        rows: list[ActionRow] = []
        async with self.session() as s:
            for i, p in enumerate(proposals):
                row_id = uuid5(incident_id, f"action:{i}:{p.action_id}")
                existing = await s.get(ActionRow, row_id)
                if existing:
                    rows.append(existing)
                    continue
                row = ActionRow(
                    id=row_id,
                    incident_id=incident_id,
                    action_id=p.action_id,
                    params_json=p.params,
                    risk=p.risk,
                    reversible=p.reversible,
                    dry_run=p.dry_run,
                    rationale=p.rationale,
                    status="proposed",
                    approvals_needed=approvals_needed.get(p.action_id, 1),
                )
                s.add(row)
                s.add(_audit("remediation", "action.proposed", str(row_id), p.model_dump(mode="json")))
                rows.append(row)
            await s.commit()
        return rows

    async def get_action(self, row_id: UUID) -> ActionRow | None:
        async with self.session() as s:
            return await s.get(ActionRow, row_id)

    async def list_actions(self, incident_id: UUID) -> Sequence[ActionRow]:
        query = select(ActionRow).where(ActionRow.incident_id == incident_id).order_by(ActionRow.action_id)
        async with self.session() as s:
            return (await s.scalars(query)).all()

    async def approvals(self, row_id: UUID) -> Sequence[ApprovalRow]:
        async with self.session() as s:
            return (await s.scalars(select(ApprovalRow).where(ApprovalRow.action_row_id == row_id))).all()

    async def decide_action(
        self,
        row_id: UUID,
        actor: str,
        *,
        approve: bool,
        new_params: dict[str, Any] | None = None,
        dry_run: str | None = None,
    ) -> ActionRow:
        mine = select(ApprovalRow).where(ApprovalRow.action_row_id == row_id)
        async with self.session() as s:
            row = await s.get(ActionRow, row_id, with_for_update=True)
            if row is None:
                raise Conflict("no such action")
            if row.status != "proposed":
                raise Conflict(f"action is already {row.status}")
            diff: dict[str, Any] = {}
            if approve:
                if new_params is not None and new_params != row.params_json:
                    diff = {"from": row.params_json, "to": new_params}
                    # An edit invalidates approvals given to the earlier parameters.
                    for old in (await s.scalars(mine)).all():
                        await s.delete(old)
                    await s.flush()
                    row.params_json = new_params
                    row.dry_run = dry_run or row.dry_run
                s.add(ApprovalRow(action_row_id=row_id, approver=actor, params_diff=diff))
                try:
                    await s.flush()
                except IntegrityError as exc:
                    raise Conflict("the same person cannot approve twice") from exc
                given = len((await s.scalars(mine)).all())
                if given >= row.approvals_needed:
                    row.status = "approved"
            else:
                row.status = "rejected"
            row.approver = actor
            row.decided_at = row.updated_at = now()
            verb = "action.approved" if approve else "action.rejected"
            s.add(_audit(actor, verb, str(row_id), {"diff": diff, "status": row.status}))
            await s.commit()
            return row

    async def claim_action(self, row_id: UUID, expected: str, target: str) -> bool:
        """Atomic compare-and-set, so an action can never be started twice."""
        async with self.session() as s:
            result = await s.execute(
                update(ActionRow)
                .where(ActionRow.id == row_id, ActionRow.status == expected)
                .values(status=target, updated_at=now())
                .returning(ActionRow.id)
            )
            claimed = result.scalar_one_or_none() is not None
            await s.commit()
            return claimed

    async def finish_action(self, row_id: UUID, actor: str, status: str, result: dict[str, Any]) -> None:
        async with self.session() as s:
            await s.execute(
                update(ActionRow)
                .where(ActionRow.id == row_id)
                .values(status=status, result_json=result, updated_at=now())
            )
            s.add(_audit(actor, f"action.{status}", str(row_id), result))
            await s.commit()

    async def stuck_actions(self, status: str, older_than_s: float) -> Sequence[UUID]:
        cutoff = now() - timedelta(seconds=older_than_s)
        query = select(ActionRow.id).where(ActionRow.status == status, ActionRow.updated_at < cutoff)
        async with self.session() as s:
            return (await s.scalars(query)).all()

    async def audit(self, actor: str, action: str, target: str, detail: dict[str, Any]) -> None:
        async with self.session() as s:
            s.add(_audit(actor, action, target, detail))
            await s.commit()

    async def rollback_requesters(self, action_row_id: UUID) -> set[str]:
        """Who asked to undo this action. The executor counts these, not queue messages."""
        query = select(AuditRow.actor).where(
            AuditRow.target == str(action_row_id), AuditRow.action == "action.rollback_requested"
        )
        async with self.session() as s:
            return set((await s.scalars(query)).all())

    async def audit_entries(self, target: str | None = None, limit: int = 200) -> Sequence[AuditRow]:
        query = select(AuditRow).order_by(AuditRow.id.desc()).limit(limit)
        if target:
            query = query.where(AuditRow.target == target)
        async with self.session() as s:
            return (await s.scalars(query)).all()

    # ---------------------------------------------------------- recorded LLM responses
    async def get_llm_response(self, key: str) -> dict[str, Any] | None:
        async with self.session() as s:
            row = await s.get(LlmResponseRow, key)
            return dict(row.response_json) if row else None

    async def put_llm_response(self, key: str, model: str, response: dict[str, Any]) -> None:
        async with self.session() as s:
            if await s.get(LlmResponseRow, key):
                return
            s.add(LlmResponseRow(key=key, model=model, response_json=response))
            try:
                await s.commit()
            except IntegrityError:  # a concurrent identical call recorded it first
                await s.rollback()

    # ------------------------------------------------------------------- knowledge
    async def upsert_kb(self, row: KbDocumentRow) -> None:
        async with self.session() as s:
            await s.merge(row)
            await s.commit()

    async def kb_all(self) -> Sequence[KbDocumentRow]:
        async with self.session() as s:
            return (await s.scalars(select(KbDocumentRow).order_by(KbDocumentRow.id))).all()

    async def kb_nearest(self, embedding: list[float], k: int) -> list[str]:
        """Vector search in the database (Postgres only)."""
        query = select(KbDocumentRow.id).order_by(KbDocumentRow.embedding.cosine_distance(embedding)).limit(k)
        async with self.session() as s:
            return list((await s.scalars(query)).all())

    @property
    def is_postgres(self) -> bool:
        return self.engine.dialect.name == "postgresql"

    # ------------------------------------------------------------------------ eval
    async def save_eval(self, run: EvalRunRow, results: Sequence[EvalResultRow]) -> None:
        async with self.session() as s:
            s.add(run)
            await s.flush()
            s.add_all(results)
            await s.commit()


def _configure_sqlite(engine: AsyncEngine) -> None:
    @event.listens_for(engine.sync_engine, "connect")
    def on_connect(connection: Any, _record: Any) -> None:
        connection.isolation_level = None  # we issue BEGIN ourselves, below
        cursor = connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA busy_timeout=20000")
        cursor.close()

    @event.listens_for(engine.sync_engine, "begin")
    def on_begin(connection: Any) -> None:
        # Take the write lock up front. A transaction that reads and then writes would otherwise
        # fail with "database is locked" as soon as another writer commits in between.
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def _audit(actor: str, action: str, target: str, detail: dict[str, Any]) -> AuditRow:
    return AuditRow(
        actor=actor, action=action, target=target, payload_hash=payload_hash(detail), detail_json=detail
    )


def plain(row: Base) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for column in row.__table__.columns:
        value = getattr(row, column.name)
        if isinstance(value, datetime):
            value = value.isoformat()
        elif isinstance(value, UUID):
            value = str(value)
        out[column.name] = value
    return out
