"""``init_redis()`` against a real Redis Cluster (service ``redis-cluster``).

Counts are asserted per command as deltas: redis-py runs its own topology refresh
(``CLUSTER SLOTS``) through ``execute_command`` while it follows a redirect, and that
is counted correctly as one more command, so a whole-dict comparison would be flaky.
"""

import asyncio
import inspect
import threading
import uuid
from typing import Any, Awaitable, Callable

import pytest
import redis
import redis.asyncio
import redis.asyncio.retry
import redis.backoff
import redis.retry
from redis.asyncio.cluster import ClusterNode as AsyncNode
from redis.asyncio.cluster import RedisCluster as AsyncCluster
from redis.cluster import ClusterNode, RedisCluster

from tests.integration.conftest import ARG, KEY, VALUE, Redirect

pytestmark = pytest.mark.integration

MARKERS = (ARG, KEY, VALUE, "WRONGTYPE", "MOVED ")
VERSION = tuple(int(p) for p in redis.__version__.split(".")[:2])
REDIS_PY_AT_LEAST_8_2 = VERSION >= (8, 2)
needs_8_2 = pytest.mark.skipif(
    not REDIS_PY_AT_LEAST_8_2,
    reason=(
        "redis-py < 8.2 fails concurrent async cluster pipelines after a slot move "
        "(TypeError or AttributeError 'writelines'), with or without observe_kit"
    ),
)
KINDS = ["sync", "async"]
needs_transactions = pytest.mark.skipif(
    VERSION < (6, 2), reason="cluster transactions (WATCH) need redis-py 6.2+"
)


def _tag() -> str:
    """A fresh hash tag, so every run and test uses its own slot and its own keys."""
    return "{" + uuid.uuid4().hex[:10] + "}"


def _sync_client(nodes: list[tuple[str, int]], **kwargs: Any) -> RedisCluster:
    return RedisCluster(startup_nodes=[ClusterNode(h, p) for h, p in nodes], **kwargs)


async def _async_client(nodes: list[tuple[str, int]], **kwargs: Any) -> AsyncCluster:
    client = AsyncCluster(startup_nodes=[AsyncNode(h, p) for h, p in nodes], **kwargs)
    await client.initialize()
    return client


def _failure(exc: BaseException) -> tuple[str, str]:
    return type(exc).__name__, str(exc)


def _snapshot(capture: Any) -> dict[tuple[str, str], float]:
    commands = ("PIPELINE", "GET", "SET", "LPUSH", "WATCH", "NOSUCHCMD")
    return {(c, s): capture.total(c, s) for c in commands for s in ("ok", "error")}


def _errorstat(nodes: list[tuple[str, int]], error: str) -> int:
    """How many ``error`` replies (MOVED, ASK) the servers have sent so far."""
    total = 0
    for host, port in nodes:
        stats = redis.Redis(host=host, port=port).info("errorstats")
        total += stats.get(f"errorstat_{error}", {}).get("count", 0)
    return total


def _delta(capture: Any, before: dict[tuple[str, str], float]) -> dict[tuple[str, str], int]:
    now = _snapshot(capture)
    return {k: int(now[k] - before[k]) for k in now if now[k] != before[k]}


class _Ops:
    """The same few operations on a sync or an async cluster client."""

    def __init__(self, kind: str, nodes: list[tuple[str, int]], no_retry: bool = False) -> None:
        self.kind, self.nodes = kind, nodes
        self.client_kwargs: dict[str, Any] = {}
        if no_retry:
            retry_class = redis.asyncio.retry.Retry if kind == "async" else redis.retry.Retry
            self.client_kwargs["retry"] = retry_class(redis.backoff.NoBackoff(), 0)

    def run(self, scenario: Callable[[Any], Awaitable[Any]]) -> Any:
        """Run ``scenario(client)``; sync clients are wrapped so the scenario can await."""

        async def main() -> Any:
            if self.kind == "async":
                client = await _async_client(self.nodes, **self.client_kwargs)
                try:
                    return await scenario(client)
                finally:
                    await client.aclose()
            client = _sync_client(self.nodes, **self.client_kwargs)
            try:
                return await scenario(_Awaiting(client))
            finally:
                client.close()

        return asyncio.run(main())


class _Awaiting:
    """Adapter: lets one ``async def`` scenario drive a sync client (calls just run inline)."""

    def __init__(self, client: RedisCluster) -> None:
        self._client = client

    def __getattr__(self, name: str) -> Any:
        target = getattr(self._client, name)
        if not callable(target):
            return target

        async def call(*args: Any, **kwargs: Any) -> Any:
            return target(*args, **kwargs)

        return call

    def pipeline(self, **kwargs: Any) -> "_AwaitingPipeline":
        return _AwaitingPipeline(self._client.pipeline(**kwargs))


class _AwaitingPipeline:
    def __init__(self, pipe: Any) -> None:
        self._pipe = pipe

    async def __aenter__(self) -> "_AwaitingPipeline":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        self._pipe.reset()

    def __getattr__(self, name: str) -> Any:
        target = getattr(self._pipe, name)
        if name in {"watch", "execute", "reset"}:

            async def call(*args: Any, **kwargs: Any) -> Any:
                return target(*args, **kwargs)

            return call
        return target


def test_cluster_is_up(redis_cluster_nodes):
    assert len(redis_cluster_nodes) == 3


async def _scenario(client: Any, tag: str) -> list[tuple[str, str, str]]:
    """The same steps with or without ``init_redis()``; returns what the caller saw."""
    out: list[tuple[str, str, str]] = []

    async def step(name: str, call: Callable[[], Awaitable[Any]]) -> None:
        try:
            await call()
            out.append((name, "ok", ""))
        except Exception as exc:
            out.append((name, *_failure(exc)))

    keys = [f"{tag[:-1]}{n}}}:{KEY}" for n in range(3)]  # three different slots

    async def spread() -> None:
        for key in keys:
            await client.set(key, VALUE)
        for key in keys:
            assert await client.get(key) == VALUE.encode()

    async def same_slot_pipeline() -> None:
        pipe = client.pipeline()
        pipe.set(f"{tag}:a", VALUE)
        pipe.set(f"{tag}:b", VALUE)
        pipe.get(f"{tag}:a")
        assert (await pipe.execute())[-1] == VALUE.encode()

    async def failing_pipeline() -> None:
        pipe = client.pipeline()
        pipe.lpush(f"{tag}:a", VALUE)  # a string key: WRONGTYPE
        pipe.get(f"{tag}:b")
        await pipe.execute()

    await step("spread keys", spread)
    await step("same-slot pipeline", same_slot_pipeline)
    await step("failing pipeline", failing_pipeline)
    await step(
        "unknown command",
        lambda: client.execute_command("NOSUCHCMD", f"{ARG}-1", target_nodes="primaries"),
    )
    return out


@pytest.mark.parametrize("kind", KINDS)
def test_commands_and_pipelines_leak_free_and_exceptions_unchanged(
    kind, redis_cluster_nodes, redis_capture
):
    ops = _Ops(kind, redis_cluster_nodes)
    tag = _tag()  # the same keys both times: server messages name them
    before = ops.run(lambda c: _scenario(c, tag))  # init_redis() not called yet
    redis_capture.start()
    snap = _snapshot(redis_capture)
    after = ops.run(lambda c: _scenario(c, tag))
    assert after == before  # same classes and messages
    # The unknown command fails with a redis-py error class that differs between versions.
    # (redis-py 8.1.0 rejects it client-side, so there the message never echoes the argument.)
    assert [n for _, n, _ in after[:3]] == ["ok", "ok", "ResponseError"]
    assert after[3][1] != "ok"
    redis_capture.assert_clean(*MARKERS)
    delta = _delta(redis_capture, snap)
    assert delta[("PIPELINE", "ok")] == 1
    assert delta[("PIPELINE", "error")] == 1


@pytest.mark.parametrize("redirect", ["moved", "ask"])
@pytest.mark.parametrize("kind", KINDS)
def test_moved_and_ask_pipelines_count_once(kind, redirect, redis_cluster_nodes, redis_capture):
    tag = _tag()
    keys = [f"{tag}:{KEY}{n}" for n in range(3)]
    target = Redirect(redis_cluster_nodes, keys[0])
    ops = _Ops(kind, redis_cluster_nodes)
    redis_capture.start()

    async def scenario(client: Any) -> tuple[dict[tuple[str, str], int], list[str]]:
        warm = client.pipeline()  # learn the slot map before the slot moves
        warm.get(keys[0])
        await warm.execute()
        getattr(target, redirect)()
        sent = _errorstat(redis_cluster_nodes, redirect.upper())
        redis_capture.exporter.clear()
        snap = _snapshot(redis_capture)
        pipe = client.pipeline()
        pipe.get(keys[0])
        pipe.set(keys[1], VALUE)
        await pipe.execute()
        redirected = _delta(redis_capture, snap)
        names = [span.name for span in redis_capture.spans()]
        # the server really redirected, so the counts below are about a redirect
        assert _errorstat(redis_cluster_nodes, redirect.upper()) > sent
        snap = _snapshot(redis_capture)
        await client.get(keys[0])  # a later command on the same thread or task is recorded
        assert _delta(redis_capture, snap) == {("GET", "ok"): 1}
        return redirected, names

    try:
        delta, names = ops.run(scenario)
    finally:
        target.restore()
    # One span for the whole pipeline (named after its first command). Without the
    # suppression around ClusterPipeline.execute, redis-py's retries add GET, SET, GET spans.
    assert names == ["GET"]
    assert delta[("PIPELINE", "ok")] == 1
    assert not {k for k in delta if k[0] in {"GET", "SET"}}  # the pipeline's own commands
    redis_capture.assert_clean(*MARKERS)
    assert not [r for r in redis_capture.records() if r.getMessage() == "redis command failed"]


@needs_transactions
@pytest.mark.parametrize("kind", KINDS)
def test_cluster_watch_transaction(kind, redis_cluster_nodes, redis_capture):
    tag = _tag()
    key = f"{tag}:{KEY}"
    target = Redirect(redis_cluster_nodes, key)
    ops = _Ops(kind, redis_cluster_nodes)
    redis_capture.start()

    async def watch_error(client: Any) -> dict[tuple[str, str], int]:
        snap = _snapshot(redis_capture)
        async with client.pipeline(transaction=True) as pipe:
            await pipe.watch(key)
            await client.set(key, VALUE)  # a second writer
            pipe.multi()
            pipe.set(key, "x")
            with pytest.raises(redis.WatchError):
                await pipe.execute()
        return _delta(redis_capture, snap)

    delta = ops.run(watch_error)
    assert delta[("WATCH", "ok")] == 1 and delta[("PIPELINE", "ok")] == 1
    assert ("WATCH", "error") not in delta and ("PIPELINE", "error") not in delta
    assert not [r for r in redis_capture.records() if r.getMessage() == "redis command failed"]
    watch_spans = [s for s in redis_capture.spans() if s.name == "WATCH"]
    assert watch_spans and all(s.attributes["db.system"] == "redis" for s in watch_spans)

    async def watch_moved(client: Any) -> dict[tuple[str, str], int]:
        await client.get(key)
        target.moved()
        snap = _snapshot(redis_capture)
        sent = _errorstat(redis_cluster_nodes, "MOVED")
        async with client.pipeline(transaction=True) as pipe:
            await pipe.watch(key)
        assert _errorstat(redis_cluster_nodes, "MOVED") > sent  # a real redirect
        return _delta(redis_capture, snap)

    try:
        moved = ops.run(watch_moved)
    finally:
        target.restore()
    assert moved[("WATCH", "ok")] == 1
    redis_capture.assert_clean(*MARKERS)


async def _maybe(value: Any) -> Any:
    """Await ``value`` if it is awaitable: a sync pipeline runs a command at once, an async one
    returns a coroutine."""
    return await value if inspect.isawaitable(value) else value


@needs_transactions
@pytest.mark.parametrize("redirect", [None, "moved"])
@pytest.mark.parametrize("kind", KINDS)
def test_cluster_commands_while_watching(kind, redirect, redis_cluster_nodes, redis_capture):
    """docs/redis.md: commands run while watching are recorded, also on a moved slot."""
    tag = _tag()
    key, other, string_key = f"{tag}:{KEY}", f"{tag}:{KEY}-w", f"{tag}:{KEY}-s"
    target = Redirect(redis_cluster_nodes, key)
    ops = _Ops(kind, redis_cluster_nodes)
    redis_capture.start()

    async def scenario(client: Any) -> dict[tuple[str, str], int]:
        await client.set(string_key, VALUE)  # a string: LPUSH on it fails
        await client.get(key)  # learn the slot map before the slot moves
        if redirect:
            target.moved()
        snap = _snapshot(redis_capture)
        sent = _errorstat(redis_cluster_nodes, "MOVED")
        async with client.pipeline(transaction=True) as pipe:
            await pipe.watch(key)
            await _maybe(pipe.get(key))  # these two run at once, while watching
            await _maybe(pipe.set(other, VALUE))
            pipe.multi()
            pipe.set(key, "x")
            await pipe.execute()
        async with client.pipeline(transaction=True) as pipe:
            await pipe.watch(string_key)
            with pytest.raises(redis.ResponseError):
                await _maybe(pipe.lpush(string_key, VALUE))
        if redirect:
            assert _errorstat(redis_cluster_nodes, "MOVED") > sent  # a real redirect
        return _delta(redis_capture, snap)

    try:
        delta = ops.run(scenario)
    finally:
        target.restore()
    wanted = {
        ("WATCH", "ok"): 2,
        ("GET", "ok"): 1,
        ("SET", "ok"): 1,
        ("PIPELINE", "ok"): 1,
        ("LPUSH", "error"): 1,
    }
    assert {k: v for k, v in delta.items() if k in wanted} == wanted
    assert not {k for k in delta if k[0] in {c for c, _ in wanted} and k not in wanted}
    redis_capture.assert_clean(*MARKERS)


def _plain_sync_scenario(client: RedisCluster, tag: str) -> list[tuple[str, str, str]]:
    """Plain calls on a sync cluster client: no asyncio, no adapter."""
    key, string_key = f"{tag}:{KEY}", f"{tag}:{KEY}-s"
    out: list[tuple[str, str, str]] = []

    def step(name: str, call: Callable[[], Any]) -> None:
        try:
            call()
            out.append((name, "ok", ""))
        except Exception as exc:
            out.append((name, *_failure(exc)))

    def ok_pipeline() -> None:
        pipe = client.pipeline()
        pipe.set(key, VALUE)
        pipe.get(key)
        pipe.execute()

    def failing_pipeline() -> None:
        pipe = client.pipeline()
        pipe.lpush(string_key, VALUE)
        pipe.get(key)
        pipe.execute()

    def watch_error() -> None:
        with client.pipeline(transaction=True) as pipe:
            pipe.watch(key)
            client.set(key, "other")  # a second writer
            pipe.multi()
            pipe.set(key, "x")
            pipe.execute()

    step("set", lambda: client.set(string_key, VALUE))
    step("wrong type", lambda: client.lpush(string_key, VALUE))
    step("pipeline", ok_pipeline)
    step("failing pipeline", failing_pipeline)
    if VERSION >= (6, 2):
        step("watch error", watch_error)
    return out


def test_sync_cluster_without_an_event_loop(redis_cluster_nodes, redis_capture):
    tag = _tag()
    ask_key = f"{_tag()}:{KEY}"  # absent from the cluster, so ASK is what the server answers
    target = Redirect(redis_cluster_nodes, ask_key)
    transactions = VERSION >= (6, 2)

    def run(call: Callable[[RedisCluster], Any], **kwargs: Any) -> Any:
        client = _sync_client(redis_cluster_nodes, **kwargs)
        try:
            return call(client)
        finally:
            client.close()

    def watch_on_ask(client: RedisCluster) -> tuple[str, str]:
        try:
            client.get(ask_key)
            target.ask()
            with client.pipeline(transaction=True) as pipe:
                pipe.watch(ask_key)
        except Exception as exc:
            return _failure(exc)
        finally:
            target.restore()
        return "ok", ""

    no_retry = {"retry": redis.retry.Retry(redis.backoff.NoBackoff(), 0)}
    before = run(lambda c: _plain_sync_scenario(c, tag))  # init_redis() not called yet
    if transactions:
        ask_before = run(watch_on_ask, **no_retry)
    redis_capture.start()
    snap = _snapshot(redis_capture)
    after = run(lambda c: _plain_sync_scenario(c, tag))
    delta = _delta(redis_capture, snap)
    assert after == before  # same classes and messages
    assert [n for _, n, _ in after[:2]] == ["ok", "ResponseError"]
    assert after[3][1] == "ResponseError"
    assert delta[("LPUSH", "error")] == 1
    assert delta[("PIPELINE", "error")] == 1
    assert delta[("PIPELINE", "ok")] == (2 if transactions else 1)
    if transactions:
        assert after[4][1] == "WatchError"
        assert delta[("WATCH", "ok")] == 1
        assert ("WATCH", "error") not in delta
        ask_after = run(watch_on_ask, **no_retry)
        assert ask_before[0] != "ok"  # redis-py raises AskError for WATCH on an ASK slot
        assert ask_after == ask_before
    redis_capture.assert_clean(*MARKERS)


@needs_transactions
@pytest.mark.parametrize("kind", KINDS)
def test_cluster_watch_on_an_ask_slot_raises_the_same_exception(
    kind, redis_cluster_nodes, redis_capture
):
    tag = _tag()
    key = f"{tag}:{KEY}"
    target = Redirect(redis_cluster_nodes, key)
    # no retries: redis-py would otherwise retry the AskError with backoff (about 7 s)
    ops = _Ops(kind, redis_cluster_nodes, no_retry=True)

    async def scenario(client: Any) -> tuple[str, str]:
        await client.get(key)
        try:
            async with client.pipeline(transaction=True) as pipe:
                await pipe.watch(key)
        except Exception as exc:
            return _failure(exc)
        return "ok", ""

    try:
        target.ask()
        before = ops.run(scenario)  # init_redis() not called yet
        redis_capture.start()
        after = ops.run(scenario)
    finally:
        target.restore()
    assert before[0] != "ok"  # redis-py raises AskError here
    assert after == before  # and observe_kit must not change that
    redis_capture.assert_clean(*MARKERS)


WORKERS, LOOPS, ROUNDS = 8, 5, 3


def _expected() -> dict[tuple[str, str], int]:
    n = WORKERS * LOOPS
    return {
        ("PIPELINE", "ok"): n,
        ("PIPELINE", "error"): n,
        ("GET", "ok"): n,
        ("LPUSH", "error"): n,
    }


def _check_concurrent(delta: dict[tuple[str, str], int], expected: dict[Any, int]) -> None:
    """Exact counts for the commands under test; topology refreshes are ignored."""
    assert {k: v for k, v in delta.items() if k in expected} == expected


def _thread_worker(client: RedisCluster, hot: list[str], string_key: str, errors: list) -> None:
    try:
        for _ in range(LOOPS):
            pipe = client.pipeline()
            for key in hot:
                pipe.get(key)
            pipe.execute()
            client.get(string_key)
            pipe = client.pipeline()
            pipe.get(hot[0]).lpush(string_key, VALUE)
            with pytest.raises(redis.ResponseError):
                pipe.execute()
            with pytest.raises(redis.ResponseError):
                client.lpush(string_key, VALUE)
    except BaseException as exc:  # reported by the test, a thread would swallow it
        errors.append(exc)


async def _task_worker(client: Any, hot: list[str], string_key: str) -> None:
    for _ in range(LOOPS):
        pipe = client.pipeline()
        for key in hot:
            pipe.get(key)
        await pipe.execute()
        await client.get(string_key)
        pipe = client.pipeline()
        pipe.get(hot[0]).lpush(string_key, VALUE)
        with pytest.raises(redis.ResponseError):
            await pipe.execute()
        with pytest.raises(redis.ResponseError):
            await client.lpush(string_key, VALUE)


def _keys(tag: str) -> tuple[list[str], str]:
    return [f"{tag}:{KEY}{n}" for n in range(3)], f"{tag}:{KEY}-string"


def test_concurrent_pipelines_after_a_slot_move_threads(redis_cluster_nodes, redis_capture):
    hot, string_key = _keys(_tag())
    target = Redirect(redis_cluster_nodes, hot[0])
    redis_capture.start()
    client = _sync_client(redis_cluster_nodes)
    try:
        client.set(string_key, VALUE)
        client.get(hot[0])
        for _ in range(ROUNDS):
            target.moved()
            snap = _snapshot(redis_capture)
            errors: list[BaseException] = []
            threads = [
                threading.Thread(target=_thread_worker, args=(client, hot, string_key, errors))
                for _ in range(WORKERS)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            assert not errors, [type(e).__name__ for e in errors]
            _check_concurrent(_delta(redis_capture, snap), _expected())
    finally:
        target.restore()
        client.close()
    redis_capture.assert_clean(*MARKERS)


@needs_8_2
def test_concurrent_pipelines_after_a_slot_move_tasks(redis_cluster_nodes, redis_capture):
    hot, string_key = _keys(_tag())
    target = Redirect(redis_cluster_nodes, hot[0])
    redis_capture.start()

    async def main() -> None:
        client = await _async_client(redis_cluster_nodes)
        try:
            await client.set(string_key, VALUE)
            await client.get(hot[0])
            for _ in range(ROUNDS):
                target.moved()
                snap = _snapshot(redis_capture)
                workers = (_task_worker(client, hot, string_key) for _ in range(WORKERS))
                await asyncio.gather(*workers)
                _check_concurrent(_delta(redis_capture, snap), _expected())
        finally:
            await client.aclose()

    try:
        asyncio.run(main())
    finally:
        target.restore()
    redis_capture.assert_clean(*MARKERS)


@needs_8_2
def test_cancelled_async_pipeline_then_slot_move(redis_cluster_nodes, redis_capture):
    hot, string_key = _keys(_tag())
    target = Redirect(redis_cluster_nodes, hot[0])
    redis_capture.start()

    async def main() -> None:
        client = await _async_client(redis_cluster_nodes)
        try:
            await client.set(string_key, VALUE)
            await client.get(hot[0])
            pipe = client.pipeline()
            pipe.blpop(f"{hot[0]}-queue", timeout=2)
            with pytest.raises((asyncio.TimeoutError, redis.RedisError)):
                await asyncio.wait_for(pipe.execute(), 0.2)
            snap = _snapshot(redis_capture)
            await client.get(string_key)  # the cancelled pipeline did not hide this task
            assert _delta(redis_capture, snap) == {("GET", "ok"): 1}
            target.moved()
            snap = _snapshot(redis_capture)
            await asyncio.gather(*(_task_worker(client, hot, string_key) for _ in range(WORKERS)))
            _check_concurrent(_delta(redis_capture, snap), _expected())
        finally:
            await client.aclose()

    try:
        asyncio.run(main())
    finally:
        target.restore()
    redis_capture.assert_clean(*MARKERS)
