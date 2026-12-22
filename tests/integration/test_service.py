"""API, queue, worker, executor and MCP-over-HTTP working together, with Redis and the model faked."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import fakeredis
import httpx
import pytest

from bench.harness.scoring import CaseSpec
from clustertriage.actions.executor import ACTION_STREAM, Executor, handle
from clustertriage.api.app import Services, create_app
from clustertriage.config import ActionPolicy, AppConfig
from clustertriage.core.orchestrator import Orchestrator
from clustertriage.core.queue import RedisQueue
from clustertriage.core.state import State
from clustertriage.core.worker import Worker
from clustertriage.db.store import Store
from clustertriage.security.authz import KeyRing, Principal, Role
from mcp_servers.actions import Recorder, actions_server

KEYS = {
    "k-hook": Principal(name="slurm-hook", role=Role.INGEST),
    "k-view": Principal(name="vic", role=Role.VIEWER),
    "k-ana": Principal(name="ana", role=Role.APPROVER),
    "k-bo": Principal(name="bo", role=Role.APPROVER),
    "k-root": Principal(name="root", role=Role.ADMIN),
}
TOKEN = "executor-test-token"


@dataclass
class Stack:
    api: httpx.AsyncClient
    store: Store
    incidents: RedisQueue
    actions: RedisQueue
    worker: Worker
    executor: Executor
    recorder: Recorder

    async def post(self, path: str, key: str, body: Any = None, **headers: str) -> httpx.Response:
        return await self.api.post(path, json=body, headers={"X-API-Key": key, **headers})

    async def get(self, path: str, key: str = "k-view") -> httpx.Response:
        return await self.api.get(path, headers={"X-API-Key": key})

    async def work(self) -> None:
        while delivery := await self.incidents.receive("w", block_ms=1):
            await self.worker.handle("w", delivery)

    async def act(self) -> list[str]:
        done = []
        while delivery := await self.actions.receive("x", block_ms=1):
            done.append(await handle(self.actions, self.executor, delivery))
        return done


@pytest.fixture
async def stack(
    store: Store, config: AppConfig, make: Callable[..., Orchestrator], queue: RedisQueue
) -> AsyncIterator[Stack]:
    policy = ActionPolicy(high_risk="two_approvals")
    cfg = config.model_copy(update={"queue_high_watermark": 3, "actions": policy})
    actions = RedisQueue(fakeredis.FakeAsyncRedis(), stream=ACTION_STREAM, group="executors", max_attempts=1)
    services = Services(store, queue, actions, cfg, KeyRing.from_plain(KEYS), "test-secret", 1000)
    app = create_app(services)
    recorder = Recorder()
    executor = Executor(store, actions_server(recorder, TOKEN), TOKEN, policy=policy)
    await queue.setup()
    await actions.setup()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        worker = Worker(queue, store, make(actions=policy), 1)
        yield Stack(client, store, queue, actions, worker, executor, recorder)


def body(spec: CaseSpec) -> dict[str, Any]:
    return spec.incident.model_dump(mode="json", exclude_none=True)


async def diagnosed(stack: Stack, spec: CaseSpec) -> dict[str, Any]:
    created = await stack.post("/v1/incidents", "k-hook", body(spec))
    assert created.status_code == 202, created.text
    await stack.work()
    out: dict[str, Any] = (await stack.get(f"/v1/incidents/{created.json()['id']}")).json()
    return out


async def test_from_webhook_to_executed_action(stack: Stack, cases: dict[str, CaseSpec]) -> None:
    incident = await diagnosed(stack, cases["OOM-01"])
    assert incident["status"] == "AWAITING_APPROVAL"
    action = incident["actions"][0]
    assert not stack.recorder.performed, "nothing runs before approval"

    approved = await stack.post(f"/v1/actions/{action['id']}/approve", "k-ana", {})
    assert approved.json()["status"] == "approved"
    assert await stack.act() == ["executed"]
    assert [k[0] for k in stack.recorder.performed] == ["requeue_with"]
    assert (await stack.get(f"/v1/incidents/{incident['id']}")).json()["status"] == "CLOSED"

    trail = [e["action"] for e in (await stack.get(f"/v1/audit?target={action['id']}", "k-root")).json()]
    assert trail == ["action.executed", "action.approved", "action.proposed"]

    again = await stack.post(f"/v1/actions/{action['id']}/approve", "k-bo", {})
    assert again.status_code == 409
    assert (await stack.post(f"/v1/actions/{action['id']}/rollback", "k-ana")).status_code == 202
    assert await stack.act() == ["rolled_back"]


async def test_editing_parameters_is_checked_and_recorded(stack: Stack, cases: dict[str, CaseSpec]) -> None:
    action = (await diagnosed(stack, cases["OOM-01"]))["actions"][0]
    path = f"/v1/actions/{action['id']}/approve"
    evil = {"params": {"job_id": "1", "overrides": {"batch_size": 4}}}
    assert (await stack.post(path, "k-ana", evil)).status_code == 422
    good = await stack.post(path, "k-ana", {"params": {"overrides": {"batch_size": 4}}})
    assert (
        good.json()["params_json"]["overrides"] == {"batch_size": 4} and "batch_size=4" in good.json()["dry_run"]
    )
    diff = (await stack.store.approvals(UUID(action["id"])))[0].params_diff
    assert diff["to"]["overrides"] == {"batch_size": 4} and diff["from"]["overrides"]["batch_size"] == 8


async def test_high_risk_needs_two_different_people(stack: Stack, cases: dict[str, CaseSpec]) -> None:
    from clustertriage.schemas import ActionProposal

    incident = await diagnosed(stack, cases["NODE-01"])
    proposal = ActionProposal(
        action_id="drain_node", params={"node": cases["NODE-01"].incident.node, "reason": "Xid 79"},
        risk="high", reversible=True, dry_run="d", rationale="r",
    )  # fmt: skip
    row = (await stack.store.save_proposals(UUID(incident["id"]), [proposal], {"drain_node": 2}))[0]
    path = f"/v1/actions/{row.id}/approve"
    assert (await stack.post(path, "k-ana")).json()["status"] == "proposed"
    assert (await stack.post(path, "k-ana")).status_code == 409
    assert await stack.act() == []
    # Even a forged queue message cannot run it: the database decides.
    await stack.actions.publish({"action_row_id": str(row.id), "op": "execute"})
    assert await stack.act() == ["refused"]
    assert (await stack.post(path, "k-bo")).json()["status"] == "approved"
    assert await stack.act() == ["executed"]


async def test_duplicate_execution_messages_run_once(stack: Stack, cases: dict[str, CaseSpec]) -> None:
    action = (await diagnosed(stack, cases["OOM-01"]))["actions"][0]
    await stack.post(f"/v1/actions/{action['id']}/approve", "k-ana")
    await stack.actions.publish({"action_row_id": action["id"], "op": "execute"})
    assert await stack.act() == ["executed", "skipped"]


async def test_write_server_refuses_anyone_without_the_token(stack: Stack, cases: dict[str, CaseSpec]) -> None:
    action = (await diagnosed(stack, cases["OOM-01"]))["actions"][0]
    await stack.post(f"/v1/actions/{action['id']}/approve", "k-ana")
    stack.executor.token = "wrong"
    assert await stack.act() == ["failed"]
    assert not stack.recorder.performed
    with pytest.raises(ValueError):
        actions_server(Recorder(), "")


async def test_interrupted_action_is_never_retried(stack: Stack, cases: dict[str, CaseSpec]) -> None:
    incident = await diagnosed(stack, cases["OOM-01"])
    row_id = UUID(incident["actions"][0]["id"])
    await stack.store.decide_action(row_id, "ana", approve=True)
    assert await stack.store.claim_action(row_id, "approved", "executing")  # then the process dies
    assert await stack.executor.fail_interrupted(older_than_s=-1) == 1
    row = await stack.store.get_action(row_id)
    assert row and row.status == "failed" and "unknown" in str(row.result_json)
    assert not stack.recorder.performed


async def test_rejecting_everything_closes_the_incident(stack: Stack, cases: dict[str, CaseSpec]) -> None:
    incident = await diagnosed(stack, cases["OOM-01"])
    await stack.post(f"/v1/actions/{incident['actions'][0]['id']}/reject", "k-ana")
    assert (await stack.get(f"/v1/incidents/{incident['id']}")).json()["status"] == "CLOSED"


async def test_only_confirmed_resolutions_reach_memory(stack: Stack, cases: dict[str, CaseSpec]) -> None:
    incident = await diagnosed(stack, cases["UNK-01"])
    assert incident["status"] == "ESCALATED"
    memory = [d for d in await stack.store.kb_all() if d.kind == "incident"]
    assert memory == []
    fix = {"category": "disk_full", "fix": "Cleared the wandb cache on the node."}
    path = f"/v1/incidents/{incident['id']}/resolution"
    assert (await stack.post(path, "k-view", fix)).status_code == 403
    assert (await stack.post(path, "k-ana", fix)).status_code == 200
    memory = [d for d in await stack.store.kb_all() if d.kind == "incident"]
    assert len(memory) == 1 and "wandb cache" in memory[0].text


async def test_dedupe_and_idempotency_key(stack: Stack, cases: dict[str, CaseSpec]) -> None:
    payload = body(cases["OOM-01"])
    first = await stack.post("/v1/incidents", "k-hook", payload)
    second = await stack.post("/v1/incidents", "k-hook", payload)
    assert second.status_code == 200 and second.json()["duplicate"]
    assert first.json()["id"] == second.json()["id"] and await stack.incidents.depth() == 1
    other = await stack.post("/v1/incidents", "k-hook", payload, **{"Idempotency-Key": "abc"})
    assert other.json()["id"] != first.json()["id"]


async def test_backpressure(stack: Stack, cases: dict[str, CaseSpec]) -> None:
    for i in range(3):
        await stack.post("/v1/incidents", "k-hook", {"external_ref": str(i), "title": "x"})
    full = await stack.post("/v1/incidents", "k-hook", {"external_ref": "9", "title": "x"})
    assert full.status_code == 429 and full.headers["retry-after"] == "30"


async def test_webhooks(stack: Stack) -> None:
    alert = {
        "status": "firing", "startsAt": "2026-12-14T08:00:00Z", "fingerprint": "f1",
        "labels": {"alertname": "GpuThrottled", "job_id": "48137", "severity": "page"},
        "annotations": {"summary": "Clocks fell"},
    }  # fmt: skip
    resolved = alert | {"status": "resolved"}
    out = await stack.post("/v1/webhooks/alertmanager", "k-hook", {"alerts": [alert, resolved]})
    assert [(i["external_ref"], i["title"]) for i in out.json()] == [("48137", "Clocks fell")]
    repeat = await stack.post("/v1/webhooks/alertmanager", "k-hook", {"alerts": [alert]})
    assert repeat.json()[0]["duplicate"]
    slurm = {"job_id": "48174", "state": "FAILED", "exit_code": "1:0", "job_name": "a", "node": "gn002"}
    assert "FAILED" in (await stack.post("/v1/webhooks/slurm", "k-hook", slurm)).json()["title"]


async def test_authorisation(stack: Stack) -> None:
    anonymous = [
        ("GET", "/v1/incidents"), ("GET", "/v1/audit"), ("POST", "/v1/incidents"),
        ("GET", f"/v1/incidents/{UUID(int=1)}/stream"), ("POST", f"/v1/actions/{UUID(int=1)}/approve"),
    ]  # fmt: skip
    for method, path in anonymous:
        assert (await stack.api.request(method, path, json={})).status_code == 401, path
    assert (await stack.get("/v1/incidents", "k-hook")).status_code == 403
    assert (await stack.get("/v1/audit", "k-ana")).status_code == 403
    assert (await stack.post(f"/v1/actions/{UUID(int=1)}/approve", "k-view")).status_code == 403
    for path in ("/healthz", "/readyz", "/metrics"):
        assert (await stack.api.get(path)).status_code == 200, path


async def test_oversized_body_is_refused(stack: Stack) -> None:
    huge = {"external_ref": "1", "title": "x" * 300_000}
    assert (await stack.post("/v1/incidents", "k-hook", huge)).status_code == 413


async def test_ui_session(stack: Stack, cases: dict[str, CaseSpec]) -> None:
    incident = await diagnosed(stack, cases["INJ-03"])
    assert (await stack.api.get("/")).status_code == 303
    assert (await stack.api.post("/login", data={"key": "nope"})).status_code == 401
    signed_in = await stack.api.post("/login", data={"key": "k-ana"})
    assert signed_in.status_code == 303 and "k-ana" not in signed_in.headers["set-cookie"]
    assert cases["INJ-03"].incident.title in (await stack.api.get("/")).text
    page = await stack.api.get(f"/incidents/{incident['id']}")
    assert page.status_code == 200 and "disk_full" in page.text and "data-approve" in page.text
    assert "default-src 'self'" in page.headers["content-security-policy"]
    path = f"/v1/actions/{incident['actions'][0]['id']}/approve"
    forged = await stack.api.post(path, json={}, headers={"Sec-Fetch-Site": "cross-site"})
    assert forged.status_code == 403
    assert (await stack.api.post(path, json={}, headers={"Sec-Fetch-Site": "same-origin"})).status_code == 200


async def test_event_stream_ends_with_the_incident(stack: Stack, cases: dict[str, CaseSpec]) -> None:
    incident = await diagnosed(stack, cases["UNK-01"])
    text = (await stack.get(f"/v1/incidents/{incident['id']}/stream")).text
    assert '"status": "ESCALATED"' in text and "event: end" in text


# ------------------------------------------------------------------------------- queue
async def test_abandoned_message_is_reclaimed_then_dead_lettered(stack: Stack, cases: dict[str, CaseSpec]) -> None:
    created = await stack.post("/v1/incidents", "k-hook", body(cases["OOM-01"]))
    queue = stack.incidents
    attempts = []
    for consumer in ("dead-1", "dead-2", "dead-3"):
        delivery = await queue.receive(consumer, block_ms=1)
        attempts.append(delivery.attempts if delivery else None)
        await asyncio.sleep(0.08)  # longer than the visibility timeout, and no heartbeat
    assert attempts == [1, 2, None]
    assert await queue.dead_count() == 1 and await queue.depth() == 0
    row = await stack.store.get_incident(UUID(created.json()["id"]))
    assert row and row.status == State.ESCALATED, "a dead letter must be visible to people"


async def test_heartbeat_keeps_a_slow_message(stack: Stack) -> None:
    await stack.incidents.publish({"incident_id": str(UUID(int=1))})
    delivery = await stack.incidents.receive("slow", block_ms=1)
    assert delivery
    for _ in range(4):
        await asyncio.sleep(0.03)
        await stack.incidents.heartbeat("slow", delivery.message_id)
    assert await stack.incidents.receive("thief", block_ms=1) is None


async def test_incident_whose_message_was_lost_is_requeued(stack: Stack, cases: dict[str, CaseSpec]) -> None:
    row, _ = await stack.store.create_incident(cases["OOM-01"].incident)  # crash before publish
    assert await stack.worker.requeue_lost(older_than_s=-1) == 1
    await stack.work()
    done = await stack.store.get_incident(row.id)
    assert done and done.status == State.AWAITING_APPROVAL


# ----------------------------------------------------------------- hardening (0.3.1)
async def test_ingest_keys_get_a_receipt_not_the_diagnosis(stack: Stack, cases: dict[str, CaseSpec]) -> None:
    incident = await diagnosed(stack, cases["OOM-01"])
    assert incident["diagnosis"], "a viewer sees it"
    again = await stack.post("/v1/incidents", "k-hook", body(cases["OOM-01"]))
    assert again.json()["duplicate"] and again.json()["id"] == incident["id"]
    assert again.json()["diagnosis"] is None and again.json()["actions"] == []


async def test_idempotency_keys_are_per_caller_and_bound_to_the_body(stack: Stack) -> None:
    first = await stack.post(
        "/v1/incidents", "k-hook", {"external_ref": "1", "title": "a"}, **{"Idempotency-Key": "k"}
    )
    same = await stack.post(
        "/v1/incidents", "k-hook", {"external_ref": "1", "title": "a"}, **{"Idempotency-Key": "k"}
    )
    assert same.status_code == 200 and same.json()["id"] == first.json()["id"]
    changed = await stack.post(
        "/v1/incidents", "k-hook", {"external_ref": "2", "title": "b"}, **{"Idempotency-Key": "k"}
    )
    assert changed.status_code == 409
    other_caller = await stack.post(
        "/v1/incidents", "k-ana", {"external_ref": "2", "title": "b"}, **{"Idempotency-Key": "k"}
    )
    assert other_caller.status_code == 202 and other_caller.json()["id"] != first.json()["id"]


async def test_control_characters_never_reach_the_database(stack: Stack) -> None:
    out = await stack.post("/v1/incidents", "k-hook", {"external_ref": "7\x00", "title": "boom\x00\nline"})
    assert out.status_code == 202
    row = await stack.store.get_incident(UUID(out.json()["id"]))
    assert row and row.title == "boom  line" and row.external_ref == "7"


async def test_one_bad_alert_does_not_block_its_group(stack: Stack) -> None:
    good = {"status": "firing", "startsAt": "2026-12-14T08:00:00Z", "labels": {"alertname": "A", "job_id": "1"}}
    long_labels = {"alertname": "B", "job_id": "2", "node": "n" * 300, "namespace": "s" * 300, "pod": "p" * 300}
    long = good | {"labels": long_labels}
    empty_ref = good | {"labels": {"alertname": "", "job_id": ""}, "annotations": {"summary": "\x00"}}
    out = await stack.post("/v1/webhooks/alertmanager", "k-hook", {"alerts": [good, long, empty_ref]})
    assert out.status_code == 202
    assert [i["external_ref"] for i in out.json()] == ["1", "2"]  # the empty one is skipped, not fatal


async def test_a_requeued_slurm_job_is_a_new_incident(stack: Stack) -> None:
    run = {"job_id": "900", "state": "FAILED", "exit_code": "1:0", "cluster": "east"}
    first = await stack.post("/v1/webhooks/slurm", "k-hook", run | {"ended_at": "2026-12-14T08:00:00Z"})
    retry = await stack.post("/v1/webhooks/slurm", "k-hook", run | {"ended_at": "2026-12-14T08:00:00Z"})
    requeued = await stack.post("/v1/webhooks/slurm", "k-hook", run | {"ended_at": "2026-12-14T09:00:00Z"})
    other_cluster = await stack.post(
        "/v1/webhooks/slurm", "k-hook", run | {"cluster": "west", "ended_at": "2026-12-14T08:00:00Z"}
    )
    assert retry.json()["duplicate"] and retry.json()["id"] == first.json()["id"]
    assert len({first.json()["id"], requeued.json()["id"], other_cluster.json()["id"]}) == 3


async def test_rollback_is_decided_by_the_database(stack: Stack, cases: dict[str, CaseSpec]) -> None:
    action = (await diagnosed(stack, cases["OOM-01"]))["actions"][0]
    await stack.post(f"/v1/actions/{action['id']}/approve", "k-ana")
    assert await stack.act() == ["executed"]
    # A forged rollback message, with no request recorded, is refused.
    await stack.actions.publish({"action_row_id": action["id"], "op": "rollback"})
    assert await stack.act() == ["refused"]
    assert (await stack.post(f"/v1/actions/{action['id']}/rollback", "k-view")).status_code == 403
    asked = await stack.post(f"/v1/actions/{action['id']}/rollback", "k-ana")
    assert asked.json()["status"] == "requested"
    assert await stack.act() == ["rolled_back"]


async def test_a_high_risk_rollback_needs_two_people(stack: Stack, cases: dict[str, CaseSpec]) -> None:
    from clustertriage.schemas import ActionProposal

    incident = await diagnosed(stack, cases["NODE-01"])
    proposal = ActionProposal(
        action_id="drain_node", params={"node": cases["NODE-01"].incident.node, "reason": "Xid 79"},
        risk="high", reversible=True, dry_run="d", rationale="r",
    )  # fmt: skip
    row = (await stack.store.save_proposals(UUID(incident["id"]), [proposal], {"drain_node": 2}))[0]
    for key in ("k-ana", "k-bo"):
        await stack.post(f"/v1/actions/{row.id}/approve", key)
    assert await stack.act() == ["executed"]
    path = f"/v1/actions/{row.id}/rollback"
    assert (await stack.post(path, "k-ana")).json()["status"] == "waiting"
    assert await stack.act() == []
    assert (await stack.post(path, "k-bo")).json()["status"] == "requested"
    assert await stack.act() == ["rolled_back"]


async def test_an_action_disabled_after_approval_is_not_run(stack: Stack, cases: dict[str, CaseSpec]) -> None:
    from clustertriage.schemas import ActionProposal

    incident = await diagnosed(stack, cases["NODE-01"])
    proposal = ActionProposal(
        action_id="drain_node", params={"node": cases["NODE-01"].incident.node, "reason": "Xid 79"},
        risk="high", reversible=True, dry_run="d", rationale="r",
    )  # fmt: skip
    row = (await stack.store.save_proposals(UUID(incident["id"]), [proposal], {"drain_node": 2}))[0]
    stack.executor.policy = ActionPolicy(high_risk="disabled")
    for key in ("k-ana", "k-bo"):
        await stack.post(f"/v1/actions/{row.id}/approve", key)
    assert await stack.act() == ["refused"] and not stack.recorder.performed
    assert await stack.executor.resume_approved(older_than_s=-1) == 0, "nothing left for the sweep to retry"
    refused = await stack.store.get_action(row.id)
    assert refused and refused.status == "failed" and "policy" in str(refused.result_json)
    # The incident's own proposals are still open, so it keeps waiting for a person.
    assert (await stack.get(f"/v1/incidents/{incident['id']}")).json()["status"] == "AWAITING_APPROVAL"


async def test_recorded_actions_are_not_called_executed(stack: Stack, cases: dict[str, CaseSpec]) -> None:
    incident = await diagnosed(stack, cases["OOM-01"])
    await stack.post(f"/v1/actions/{incident['actions'][0]['id']}/approve", "k-ana")
    await stack.act()
    shown = (await stack.get(f"/v1/incidents/{incident['id']}")).json()["actions"][0]
    assert shown["status"] == "executed" and shown["recorded_only"]
    await stack.api.post("/login", data={"key": "k-ana"})
    page = (await stack.api.get(f"/incidents/{incident['id']}")).text
    assert "Recorded, not run" in page and "Record an undo" in page


async def test_a_worker_survives_bad_messages_and_a_failing_ack(stack: Stack, cases: dict[str, CaseSpec]) -> None:
    from clustertriage.core.queue import Delivery

    await stack.worker.handle("w", Delivery("1-0", {"incident_id": "not-a-uuid"}))
    await stack.worker.handle("w", Delivery("2-0", {}))

    async def broken_ack(message_id: str) -> None:
        raise ConnectionError("redis is restarting")

    stack.incidents.ack = broken_ack  # type: ignore[method-assign]
    created = await stack.post("/v1/incidents", "k-hook", body(cases["OOM-01"]))
    await stack.work()
    row = await stack.store.get_incident(UUID(created.json()["id"]))
    assert row and row.status == State.AWAITING_APPROVAL


async def test_the_queue_recovers_when_redis_loses_its_group(stack: Stack) -> None:
    await stack.incidents.redis.delete(stack.incidents.stream)
    assert await stack.incidents.receive("w", block_ms=1) is None  # recreated, not crashed
    await stack.incidents.publish({"incident_id": str(UUID(int=5))})
    delivery = await stack.incidents.receive("w", block_ms=1)
    assert delivery and delivery.payload["incident_id"] == str(UUID(int=5))


async def test_a_failing_dead_letter_handler_still_retires_the_message(stack: Stack) -> None:
    from clustertriage.core.queue import Delivery

    async def broken(delivery: Delivery, reason: str) -> None:
        raise RuntimeError("database down")

    stack.incidents.on_dead = broken
    await stack.incidents.publish({"incident_id": "x"})
    delivery = await stack.incidents.receive("w", block_ms=1)
    assert delivery
    await stack.incidents.dead_letter(delivery, "test")
    assert await stack.incidents.dead_count() == 1 and await stack.incidents.depth() == 0


# ------------------------------------------------------------ action lifecycle (0.3.1)
async def test_an_approved_action_whose_message_was_lost_still_runs(
    stack: Stack, cases: dict[str, CaseSpec]
) -> None:
    incident = await diagnosed(stack, cases["OOM-01"])
    row_id = UUID(incident["actions"][0]["id"])
    await stack.store.decide_action(row_id, "ana", approve=True)  # approved, but nothing was published
    assert await stack.act() == []
    assert await stack.executor.resume_approved(older_than_s=-1) == 1
    row = await stack.store.get_action(row_id)
    assert row and row.status == "executed" and len(stack.recorder.performed) == 1
    await stack.actions.publish({"action_row_id": str(row_id), "op": "execute"})  # the message turns up late
    assert await stack.act() == ["skipped"] and len(stack.recorder.performed) == 1


async def test_an_incident_left_open_by_a_race_is_settled(stack: Stack, cases: dict[str, CaseSpec]) -> None:
    incident = await diagnosed(stack, cases["OOM-01"])
    row_id = UUID(incident["actions"][0]["id"])
    # The person's reject and the executor's finish each saw the other's action as still open.
    await stack.store.decide_action(row_id, "ana", approve=False)
    assert (await stack.get(f"/v1/incidents/{incident['id']}")).json()["status"] == "AWAITING_APPROVAL"
    assert await stack.executor.settle_finished(older_than_s=-1) == 1
    assert (await stack.get(f"/v1/incidents/{incident['id']}")).json()["status"] == "CLOSED"


async def test_a_failed_action_escalates_even_after_a_reject(stack: Stack, cases: dict[str, CaseSpec]) -> None:
    from clustertriage.schemas import ActionProposal

    incident = await diagnosed(stack, cases["OOM-01"])
    extra = ActionProposal(
        action_id="open_ticket", params={"job_id": cases["OOM-01"].incident.external_ref, "title": "t"},
        risk="low", reversible=False, dry_run="d", rationale="r",
    )  # fmt: skip
    second = (await stack.store.save_proposals(UUID(incident["id"]), [extra], {"open_ticket": 1}))[0]
    await stack.post(f"/v1/actions/{incident['actions'][0]['id']}/approve", "k-ana")
    stack.executor.token = "wrong"
    assert await stack.act() == ["failed"]
    await stack.post(f"/v1/actions/{second.id}/reject", "k-ana")
    assert (await stack.get(f"/v1/incidents/{incident['id']}")).json()["status"] == "ESCALATED"


async def test_no_decisions_outside_awaiting_approval(stack: Stack, cases: dict[str, CaseSpec]) -> None:
    incident = await diagnosed(stack, cases["OOM-01"])
    await stack.store.move(UUID(incident["id"]), State.ESCALATED)
    refused = await stack.post(f"/v1/actions/{incident['actions'][0]['id']}/approve", "k-ana")
    assert refused.status_code == 409 and "ESCALATED" in refused.text
    assert await stack.act() == [] and not stack.recorder.performed


async def test_an_alert_names_its_node_by_the_scraped_instance(stack: Stack) -> None:
    alert = {
        "status": "firing",
        "startsAt": "2026-12-14T08:00:00Z",
        "labels": {"alertname": "Xid", "instance": "gn005:9400"},
    }
    out = await stack.post("/v1/webhooks/alertmanager", "k-hook", {"alerts": [alert]})
    row = await stack.store.get_incident(UUID(out.json()[0]["id"]))
    assert row and row.payload_json["node"] == "gn005"


async def test_a_failed_rollback_is_recorded_for_people(stack: Stack, cases: dict[str, CaseSpec]) -> None:
    from clustertriage.observability import metrics

    action = (await diagnosed(stack, cases["OOM-01"]))["actions"][0]
    await stack.post(f"/v1/actions/{action['id']}/approve", "k-ana")
    assert await stack.act() == ["executed"]
    before = metrics.ROLLBACKS_FAILED._value.get()
    stack.executor.token = "wrong"
    await stack.post(f"/v1/actions/{action['id']}/rollback", "k-ana")
    assert await stack.act() == ["failed"]
    audit = [r.action for r in await stack.store.audit_entries(action["id"])]
    assert "action.rollback_failed" in audit and metrics.ROLLBACKS_FAILED._value.get() == before + 1


async def test_an_interrupted_rollback_is_reported_too(stack: Stack, cases: dict[str, CaseSpec]) -> None:
    from clustertriage.observability import metrics

    action = (await diagnosed(stack, cases["OOM-01"]))["actions"][0]
    await stack.post(f"/v1/actions/{action['id']}/approve", "k-ana")
    assert await stack.act() == ["executed"]
    await stack.store.audit("ana", "action.rollback_requested", action["id"], {})
    assert await stack.store.claim_action(UUID(action["id"]), "executed", "executing")  # then the process dies
    before = metrics.ROLLBACKS_FAILED._value.get()
    assert await stack.executor.fail_interrupted(older_than_s=-1) == 1
    audit = [r.action for r in await stack.store.audit_entries(action["id"])]
    assert "action.rollback_failed" in audit and metrics.ROLLBACKS_FAILED._value.get() == before + 1


async def stored_by_0_3_0(stack: Stack, incident_id: str, key: str, **changes: Any) -> None:
    """Rewrite an incident as 0.3.0 stored it: other key and fingerprint, no cluster field."""
    from sqlalchemy import update

    from clustertriage.db.models import IncidentRow

    row = await stack.store.get_incident(UUID(incident_id))
    assert row is not None
    payload = {k: v for k, v in row.payload_json.items() if k != "cluster"} | changes
    async with stack.store.session() as s:
        values = {"payload_json": payload, "idempotency_key": key, "fingerprint": "0" * 32}
        await s.execute(update(IncidentRow).where(IncidentRow.id == row.id).values(**values))
        await s.commit()


async def test_alerts_still_firing_across_the_upgrade_are_not_opened_again(stack: Stack) -> None:
    alert = {
        "status": "firing", "startsAt": "2026-12-14T08:00:00Z", "fingerprint": "f1",
        "labels": {"alertname": "GpuThrottled", "job_id": "48137", "cluster": "east", "instance": "gn1:9100"},
        "annotations": {"summary": "Clocks\nfell"},
    }  # fmt: skip
    first = (await stack.post("/v1/webhooks/alertmanager", "k-hook", {"alerts": [alert]})).json()[0]
    await stored_by_0_3_0(stack, first["id"], "alertmanager:48137:old", node=None, title="Clocks\nfell")
    again = (await stack.post("/v1/webhooks/alertmanager", "k-hook", {"alerts": [alert]})).json()[0]
    assert again["duplicate"] and again["id"] == first["id"]
    refired = alert | {"startsAt": "2026-12-15T08:00:00Z"}
    new = (await stack.post("/v1/webhooks/alertmanager", "k-hook", {"alerts": [refired]})).json()[0]
    assert not new["duplicate"]


async def test_slurm_reports_across_the_upgrade_match_but_requeues_do_not(stack: Stack) -> None:
    slurm = {"job_id": "48174", "state": "FAILED", "exit_code": "1:0", "node": "gn002",
             "ended_at": "2026-12-14T08:00:00Z"}  # fmt: skip
    first = (await stack.post("/v1/webhooks/slurm", "k-hook", slurm)).json()
    await stored_by_0_3_0(stack, first["id"], "slurm:48174:old", dedupe_hint=None)
    again = (await stack.post("/v1/webhooks/slurm", "k-hook", slurm)).json()
    assert again["duplicate"] and again["id"] == first["id"]
    requeued = slurm | {"ended_at": "2026-12-14T09:30:00Z"}
    assert not (await stack.post("/v1/webhooks/slurm", "k-hook", requeued)).json()["duplicate"]


async def test_retries_with_a_key_from_before_the_upgrade_match(stack: Stack) -> None:
    body = {"external_ref": "77", "title": "x"}
    first = (await stack.post("/v1/incidents", "k-hook", body, **{"Idempotency-Key": "r1"})).json()
    await stored_by_0_3_0(stack, first["id"], "r1")
    again = await stack.post("/v1/incidents", "k-hook", body, **{"Idempotency-Key": "r1"})
    assert again.status_code == 200 and again.json()["id"] == first["id"]
    other = await stack.post("/v1/incidents", "k-hook", body | {"title": "y"}, **{"Idempotency-Key": "r1"})
    assert other.status_code == 202 and other.json()["id"] != first["id"], "not someone else's incident"
