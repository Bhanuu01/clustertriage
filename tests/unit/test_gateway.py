from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx
import pytest

from clustertriage.config import BackendConfig, GatewayConfig, ModelConfig
from clustertriage.core.budget import BudgetExceeded
from clustertriage.db.store import Store
from clustertriage.gateway.client import GatewayError, ModelGateway, ReplayMiss
from tests.conftest import no_sleep

MESSAGES = [{"role": "user", "content": "hi"}]


def ok(text: str = "{}", tokens: int = 10) -> httpx.Response:
    usage = {
        "prompt_tokens": 1000,
        "completion_tokens": tokens,
        "prompt_tokens_details": {"cached_tokens": 600},
    }
    return httpx.Response(200, json={"choices": [{"message": {"content": text}}], "usage": usage})


def gateway(handler: Any, recorder: Any = None, **changes: Any) -> ModelGateway:
    config = GatewayConfig(
        backends={
            "vllm": BackendConfig(base_url="http://vllm/v1", gpu_hourly_usd=3.6),
            "hosted": BackendConfig(
                base_url="http://hosted/v1", kind="hosted", usd_per_mtok_in=1.0, usd_per_mtok_out=2.0
            ),
        },
        models={
            "small": ModelConfig(backend="vllm", model_id="small"),
            "large": ModelConfig(backend="vllm", model_id="large"),
            "api": ModelConfig(backend="hosted", model_id="api"),
        },
        routes={"default": "large", "log": "small"},
        **changes,
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return ModelGateway(config, recorder=recorder, client=client, sleep=no_sleep)


async def call(g: ModelGateway, role: str = "verifier", **kwargs: Any) -> Any:
    return await g.complete(role, MESSAGES, "X", {"type": "object"}, **kwargs)


async def test_routes_by_role_and_meters_tokens() -> None:
    g = gateway(lambda r: ok())
    assert (await call(g, "log")).model_id == "small"
    reply = await call(g)
    assert (reply.model_id, reply.tokens_in, reply.tokens_out, reply.tokens_cached) == (
        "large",
        1000,
        10,
        600,
    )
    assert reply.cost_usd == pytest.approx(reply.latency_s * 3.6 / 3600, rel=0.5)
    assert reply.energy_j is None, "unknown energy must not be reported as zero"


async def test_retries_transient_errors_only() -> None:
    answers = [httpx.Response(429, headers={"retry-after": "1"}), httpx.Response(503), ok()]
    assert (await call(gateway(lambda r: answers.pop(0)))).text == "{}"
    count = [0]

    def bad_request(_r: httpx.Request) -> httpx.Response:
        count[0] += 1
        return httpx.Response(400, text="bad schema")

    with pytest.raises(GatewayError) as caught:
        await call(gateway(bad_request))
    assert (caught.value.code, count[0]) == ("400", 1)


async def test_falls_back_and_flags_it_then_stops_calling_the_dead_backend() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "vllm":
            raise httpx.ConnectError("down")
        return ok()

    g = gateway(handler, fallback="api")
    first = await call(g)
    assert first.fallback and first.backend == "hosted"
    assert first.cost_usd == pytest.approx((1000 * 1 + 10 * 2) / 1e6)
    await call(g)
    assert g.backends["vllm"].breaker.state == "open"
    before = calls.count("vllm")
    await call(g)
    assert calls.count("vllm") == before, "an open circuit must not be called"


async def test_slow_server_is_a_gateway_error() -> None:
    async def slow(_r: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return ok()

    g = gateway(slow, max_attempts=2)
    g.backends["vllm"].config.timeout_s = 0.05
    started = time.perf_counter()
    with pytest.raises(GatewayError) as caught:
        await call(g)
    assert caught.value.code == "timeout" and time.perf_counter() - started < 2
    assert g.backends["vllm"].breaker._failures == 2


async def test_incident_out_of_time_does_not_blame_the_server() -> None:
    """A timeout set by the incident's own budget must not open the breaker for other incidents."""

    async def slow(_r: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return ok()

    g = gateway(slow, max_attempts=3)
    for _ in range(6):
        with pytest.raises(BudgetExceeded):
            await call(g, timeout_s=0.02)
    assert g.backends["vllm"].breaker.state == "closed"


async def test_malformed_replies_are_retried_then_fail_cleanly() -> None:
    replies = iter(
        [
            httpx.Response(200, text="<html>proxy error</html>"),
            httpx.Response(200, json={"choices": []}),
            ok("{}"),
        ]
    )
    assert (await call(gateway(lambda r: next(replies)))).text == "{}"

    g = gateway(lambda r: httpx.Response(200, json={"choices": [{"no_message": 1}]}), max_attempts=2)
    with pytest.raises(GatewayError) as caught:
        await call(g)
    assert caught.value.code == "bad_response"


async def test_bad_replies_to_some_requests_do_not_shut_out_the_others() -> None:
    poisoned = {"left": 4 * 3}  # four incidents whose requests always get an empty reply, three tries each

    def reply(request: httpx.Request) -> httpx.Response:
        if poisoned["left"]:
            poisoned["left"] -= 1
            return httpx.Response(200, json={"choices": []})
        return ok()

    g = gateway(reply)
    for _ in range(4):
        with pytest.raises(GatewayError):
            await call(g)
    assert g.backends["vllm"].breaker.state == "closed"
    assert (await call(g)).text == "{}"


async def test_an_error_body_is_the_requests_fault_and_not_retried() -> None:
    calls = []

    def reply(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, json={"error": {"message": "prompt too long"}})

    with pytest.raises(GatewayError) as caught:
        await call(gateway(reply))
    assert caught.value.code == "model_error" and "prompt too long" in str(caught.value) and len(calls) == 1


async def test_waits_for_a_probe_instead_of_failing() -> None:
    """While one call checks whether a recovered server is back, others wait for the answer."""
    g = gateway(lambda r: ok())
    breaker = g.backends["vllm"].breaker
    for _ in range(breaker.threshold):
        breaker.failure()
    breaker._opened_at = time.monotonic() - breaker.cooldown_s  # cooldown over: half open
    breaker.before_call()  # someone else's probe is in flight
    waited = []

    async def sleep(seconds: float) -> None:
        waited.append(seconds)
        breaker.success()  # the probe answered

    g._sleep = sleep
    assert (await call(g)).text == "{}" and waited


async def test_recording_failure_does_not_lose_the_answer() -> None:
    class Broken:
        async def get_llm_response(self, key: str) -> None:
            return None

        async def put_llm_response(self, key: str, model: str, response: dict[str, Any]) -> None:
            raise ConnectionError("database down")

    assert (await call(gateway(lambda r: ok("{}"), recorder=Broken()))).text == "{}"


async def test_concurrency_is_limited() -> None:
    active, peak = 0, 0

    async def handler(_r: httpx.Request) -> httpx.Response:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        return ok()

    g = gateway(handler)
    g.backends["vllm"].slots = asyncio.Semaphore(3)
    await asyncio.gather(*(call(g) for _ in range(12)))
    assert peak == 3


async def test_responses_are_recorded_and_replayed(store: Store) -> None:
    await call(gateway(lambda r: ok('{"a": 1}'), store))

    def never(_r: httpx.Request) -> httpx.Response:
        raise AssertionError("replay must not call a model")

    g = gateway(never, store, cache="replay_only")
    reply = await call(g)
    assert reply.text == '{"a": 1}' and reply.from_cache
    with pytest.raises(ReplayMiss):
        await g.complete("verifier", [{"role": "user", "content": "new"}], "X", {"type": "object"})


async def test_an_upstream_outage_reported_in_a_200_body_is_retried() -> None:
    replies = iter([httpx.Response(200, json={"error": {"code": 503, "message": "upstream down"}}), ok("{}")])
    assert (await call(gateway(lambda r: next(replies)))).text == "{}"


async def test_a_proxy_that_only_sends_junk_opens_the_breaker() -> None:
    g = gateway(lambda r: httpx.Response(200, text="<html>bad gateway</html>"))
    for _ in range(8):
        with pytest.raises(GatewayError):
            await call(g)
    assert g.backends["vllm"].breaker.state == "open"


@pytest.mark.parametrize(
    "error",
    [{"code": "rate_limit_exceeded", "message": "slow down"}, {"type": "server_error", "code": None},
     "upstream overloaded", {"code": 503}],
)  # fmt: skip
async def test_busy_upstreams_are_retried_whatever_their_error_looks_like(error: object) -> None:
    replies = iter([httpx.Response(200, json={"error": error}), ok("{}")])
    assert (await call(gateway(lambda r: next(replies)))).text == "{}"
