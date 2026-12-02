#
#  Copyright (c) 2023-2026 - Restate Software, Inc., Restate GmbH
#
#  This file is part of the Restate SDK for Python,
#  which is released under the MIT license.
#
#  You can find a copy of the license in file LICENSE in the root
#  directory of this repository or package, or at
#  https://github.com/restatedev/sdk-typescript/blob/main/LICENSE
#
"""Session objects against a real Restate server, on the explicit recovery protocol.

One restate-server container (``RESTATE_IMAGE``, by default the image built from the runtime's worktree with
``just docker-local-fedora``) serves the whole module, through ``restate.harness``. The services run in this process,
so a test holds a handler where it wants (``BOARD``) and plays the outside world: callees wait on awakeables the test
resolves, cancellations and signals go through the admin API.

The whole module is skipped when Docker, or the image, is not there.
"""

# pylint: disable=missing-function-docstring

import asyncio
import os
import threading
import time
import uuid
from collections import defaultdict
from datetime import timedelta
from typing import Any, Callable, Optional

import httpx2
import pytest

import restate
from restate import TerminalError, sessions
from restate.sessions import internal

IMAGE = os.environ.get("RESTATE_IMAGE", "localhost/restatedev/restate:session-objects")

# Containers are reached on IPv4 loopback: under rootless podman, "localhost" can resolve to ::1, which the port
# forwarding does not serve (testcontainers' own reaper fails on it). Read when testcontainers is first imported.
os.environ.setdefault("TESTCONTAINERS_HOST_OVERRIDE", "127.0.0.1")
# Testcontainers' reaper (Ryuk) mounts /var/run/docker.sock, which rootless podman does not serve: the module stops its
# container itself, so the reaper is off unless the caller turns it on.
os.environ.setdefault("TESTCONTAINERS_RYUK_DISABLED", "true")

INACTIVITY = timedelta(seconds=3)
"""The inactivity timeout of every session object here: what the server applies, and what the SDK's heartbeat
follows."""

ENV = {
    "RESTATE_EXPERIMENTAL_ENABLE_EXPLICIT_RECOVERY_PROTOCOL": "true",
    # Under rootless podman, the node otherwise advertises a link-local IPv6 address and never provisions.
    "RESTATE_ADVERTISED_ADDRESS": "http://127.0.0.1:5122/",
    "RESTATE_WORKER__INVOKER__INACTIVITY_TIMEOUT": "3s",
}

WAIT = 60.0
"""How long a test waits for anything the server does."""


# --- What the handlers report, and where a test holds them


class Board:
    """Thread-safe: the handlers run on the ASGI server's thread, the tests on pytest's."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._marked: dict[str, threading.Event] = defaultdict(threading.Event)
        self._released: dict[str, threading.Event] = defaultdict(threading.Event)
        self.values: dict[str, list[Any]] = defaultdict(list)
        self.calls: list[tuple[str, str]] = []
        """Each callee invocation, once, in the order they started: (handler:id, invocation id)."""
        self.plans: dict[str, str] = {}
        """What a callee does, by handler:id: "hold" (on an awakeable the test resolves), "fail" (terminally)."""
        self.holds: set[str] = set()
        """Where a handler waits outside Restate until the test releases it."""
        self.once: set[str] = set()
        """One-shot faults: taken by the first handler that checks for them."""

    def mark(self, name: str, value: Any = None) -> None:
        with self._lock:
            self.values[name].append(value)
            self._marked[name].set()

    def wait(self, name: str, timeout: float = WAIT) -> Any:
        with self._lock:
            event = self._marked[name]
        assert event.wait(timeout), f"never marked: {name}"
        with self._lock:
            return self.values[name][-1]

    def callee(self, name: str, invocation_id: str) -> None:
        with self._lock:
            if (name, invocation_id) not in self.calls:
                self.calls.append((name, invocation_id))

    def invocations_of(self, name: str) -> list[str]:
        with self._lock:
            return [i for n, i in self.calls if n == name]

    def order(self, names: set[str]) -> list[str]:
        with self._lock:
            return [n for n, _ in self.calls if n in names]

    def take(self, fault: str) -> bool:
        with self._lock:
            if fault in self.once:
                self.once.remove(fault)
                return True
            return False

    def release(self, name: str) -> None:
        with self._lock:
            event = self._released[name]
        event.set()

    async def outside(self, ctx: sessions.SessionContext, name: str) -> None:
        """Work outside Restate, heartbeating; held there while the test holds ``name``."""
        if name not in self.holds:
            return
        self.mark(f"outside:{name}")
        with self._lock:
            event = self._released[name]
        async with ctx.working():
            assert await asyncio.to_thread(event.wait, WAIT), f"never released: {name}"


BOARD = Board()


def is_cancellation(error: BaseException) -> bool:
    if not isinstance(error, TerminalError):
        return False
    return error.status_code == 409 and error.message == "cancelled"


def name_of(error: Optional[BaseException]) -> str:
    if error is None:
        return "ok"
    return "cancelled" if is_cancellation(error) else type(error).__name__


async def said(step: Callable[[], Any]) -> str:
    """How ``step`` ended: ``ok``, ``cancelled``, or the class name of what else it failed with."""
    try:
        await step()
        return "ok"
    except Exception as error:  # pylint: disable=broad-exception-caught
        return name_of(error)


# --- Durable callees: each waits, fails, or answers, as the test planned


async def _callee(ctx: restate.Context, handler: str, arg: str) -> str:
    name = f"{handler}:{arg}"
    BOARD.callee(name, ctx.request().id)
    plan = BOARD.plans.get(name)
    if plan == "hold":
        awakeable_id, answer = ctx.awakeable(type_hint=str)
        BOARD.mark(f"gate:{name}", awakeable_id)
        return await answer
    if plan == "fail":
        raise TerminalError(f"{handler} refused {arg}", status_code=422)
    return f"{handler} {arg}"


gate = restate.Service("Gate")


@gate.handler()
async def hold(ctx: restate.Context, arg: str) -> str:
    return await _callee(ctx, "hold", arg)


inventory = restate.Service("Inventory")


@inventory.handler()
async def reserve(ctx: restate.Context, arg: str) -> str:
    return await _callee(ctx, "reserve", arg)


@inventory.handler()
async def release(ctx: restate.Context, arg: str) -> str:
    return await _callee(ctx, "release", arg)


payments = restate.Service("Payments")


@payments.handler()
async def charge(ctx: restate.Context, arg: str) -> str:
    return await _callee(ctx, "charge", arg)


@payments.handler()
async def refund(ctx: restate.Context, arg: str) -> str:
    return await _callee(ctx, "refund", arg)


mail = sessions.SessionObject("Mail", inactivity_timeout=INACTIVITY)


@mail.handler()
async def notify(ctx: sessions.SessionContext, body: str) -> None:
    BOARD.callee(f"mail:{body}", ctx.request.id)


# --- A saga: its progress in ctx.db, compensated on a cancellation or a terminal failure

UNDO = {"reserve": ("Inventory", "release"), "charge": ("Payments", "refund")}
HAPPENED = {"started": ["reserve"], "reserved": ["charge", "reserve"], "charged": ["charge", "reserve"]}

orders = sessions.SessionObject(
    "Orders",
    migrations=["CREATE TABLE orders (id TEXT PRIMARY KEY, status TEXT NOT NULL, undo TEXT)"],
    inactivity_timeout=INACTIVITY,
)


@orders.handler()
async def place(ctx: sessions.SessionContext, id_: str) -> str:
    def call(service: str, handler: str, step: str) -> Any:
        # The same on every attempt: a repeated call reaches the invocation the first attempt started.
        return ctx.generic_call(service, handler, id_, idempotency_key=f"{ctx.request.id}/{step}")

    async def read() -> Optional[dict[str, Any]]:
        return await ctx.db.get("SELECT status, undo FROM orders WHERE id = ?", [id_])

    async def record(status: str) -> None:
        await ctx.db.execute("UPDATE orders SET status = ? WHERE id = ?", [status, id_])

    did_not_happen: Optional[str] = None

    async def step(name: str, service: str, handler: str) -> None:
        nonlocal did_not_happen
        try:
            await call(service, handler, name)
        except TerminalError as error:
            if not is_cancellation(error):
                did_not_happen = name
            raise

    async def compensate() -> None:
        order = await read()
        if order is None or order["status"] == "compensated":
            return
        undo = order["undo"] or ""
        if order["status"] != "compensating":
            undo = ",".join(s for s in HAPPENED[order["status"]] if s != did_not_happen)
            await ctx.db.execute("UPDATE orders SET status = 'compensating', undo = ? WHERE id = ?", [undo, id_])
        for s in filter(None, undo.split(",")):
            service, handler = UNDO[s]
            await call(service, handler, f"undo-{s}")
            if BOARD.take(f"crash:{id_}"):
                raise RuntimeError("crashed while compensating")
        await record("compensated")

    try:
        order = await read()
        if order is None:
            async with ctx.db.transaction() as tx:
                await tx.execute("INSERT INTO orders (id, status) VALUES (?, 'started')", [id_])
            order = {"status": "started", "undo": None}
        if order["status"] in ("compensating", "compensated"):
            raise TerminalError(f"order {id_} was cancelled")
        if order["status"] == "started":
            await step("reserve", "Inventory", "reserve")
            await BOARD.outside(ctx, id_)
            await record("reserved")
            order["status"] = "reserved"
        if order["status"] == "reserved":
            await step("charge", "Payments", "charge")
            await record("charged")
        return "charged"
    except BaseException as error:
        BOARD.mark(f"caught:{id_}", name_of(error))
        # A cancellation is a TerminalError; the attempt's end (a shutdown) is not, and the next attempt resumes.
        if not isinstance(error, TerminalError):
            raise
        await compensate()
        raise


@orders.view()
async def order_of(ctx: sessions.ViewContext, id_: str) -> Optional[dict[str, Any]]:
    return await ctx.db.get("SELECT status, undo FROM orders WHERE id = ?", [id_])


# --- Transactions under a cancellation

ledger = sessions.SessionObject(
    "Ledger",
    migrations=["CREATE TABLE rows (id INTEGER PRIMARY KEY, body TEXT)"],
    inactivity_timeout=INACTIVITY,
)


async def insert_and_send(db: sessions.Database, body: str, tag: str) -> None:
    async with db.transaction() as tx:
        await tx.get("SELECT count(*) AS n FROM rows")
        await tx.execute("INSERT INTO rows (body) VALUES (?)", [body])
        tx.generic_send("Mail", "notify", f"{tag}:{body}", key=tag)  # the tag first, as mails() reads it


def statement(ctx: sessions.SessionContext, body: str) -> Callable[[], Any]:
    return lambda: ctx.db.execute("INSERT INTO rows (body) VALUES (?)", [body])


@ledger.handler()
async def body_calls(ctx: sessions.SessionContext, spec: dict[str, Any]) -> str:
    """A transaction whose body awaits a call; it catches that call's failure if ``catches``."""
    tag, catches = spec["tag"], spec["catches"]
    in_body = "not reached"

    def work() -> Any:
        return ctx.generic_call("Gate", "hold", tag)

    async def transaction() -> None:
        nonlocal in_body
        async with ctx.db.transaction() as t:
            await t.execute("INSERT INTO rows (body) VALUES ('tx')")
            called = "ok"
            if catches:
                called = await said(work)
            else:
                await work()
            in_body = called
            t.generic_send("Mail", "notify", f"{tag}:tx", key=tag)

    tx = await said(transaction)
    after = await said(statement(ctx, "after"))
    return f"{in_body},{tx},{after}"


@ledger.handler()
async def two(ctx: sessions.SessionContext, tag: str) -> str:
    """Work outside Restate, then two transactions, then a statement."""
    await BOARD.outside(ctx, tag)
    first = await said(lambda: insert_and_send(ctx.db, "first", tag))
    second = await said(lambda: insert_and_send(ctx.db, "second", tag))
    after = await said(statement(ctx, "after"))
    return f"{first},{second},{after}"


@ledger.handler()
async def throws(ctx: sessions.SessionContext, spec: dict[str, Any]) -> str:
    """A transaction whose body writes, sends, works outside Restate, and raises; held before it begins, or in it."""
    tag, where = spec["tag"], spec["where"]

    async def transaction() -> None:
        async with ctx.db.transaction() as t:
            await t.execute("INSERT INTO rows (body) VALUES ('tx')")
            t.generic_send("Mail", "notify", f"{tag}:tx", key=tag)
            if where == "inside":
                await BOARD.outside(ctx, tag)
            await t.get("SELECT count(*) AS n FROM rows")
            raise ValueError("the body failed")

    if where == "before":
        await BOARD.outside(ctx, tag)
    tx = await said(transaction)
    after = await said(statement(ctx, "after"))
    call = await said(lambda: ctx.generic_call("Gate", "hold", f"{tag}-last"))
    return f"{tx},{after},{call}"


@ledger.view()
async def rows_of(ctx: sessions.ViewContext) -> list[str]:
    return [str(row["body"]) for row in await ctx.db.query("SELECT body FROM rows ORDER BY id")]


# --- The protocol's behaviours, one handler each

store = sessions.SessionObject(
    "Store",
    migrations=["CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT)"],
    inactivity_timeout=INACTIVITY,
)


@store.handler()
async def put(ctx: sessions.SessionContext, kv: list[str]) -> int:
    await ctx.db.execute("INSERT OR REPLACE INTO kv (k, v) VALUES (?, ?)", kv)
    (n,) = (await ctx.db.values("SELECT count(*) FROM kv"))[0]
    return int(n)  # type: ignore[arg-type]


@store.view()
async def dump(ctx: sessions.ViewContext) -> dict[str, str]:
    return {str(r["k"]): str(r["v"]) for r in await ctx.db.query("SELECT k, v FROM kv ORDER BY k")}


@store.handler()
async def silent(ctx: sessions.SessionContext, seconds: float) -> dict[str, Any]:
    """Writes, then goes silent with nothing outstanding on its first try: Restate restarts it."""
    st = internal.invocation_state(ctx)
    tries = int((await st.get("tries") or b"0").decode()) + 1
    st.set("tries", str(tries).encode())
    await ctx.db.execute("INSERT OR REPLACE INTO kv (k, v) VALUES (?, ?)", [f"try:{tries}", str(ctx.request.attempt)])
    if tries == 1:
        await asyncio.sleep(seconds)
    rows = await ctx.db.values("SELECT k FROM kv ORDER BY k")
    return {"tries": tries, "attempt": ctx.request.attempt, "rows": [r[0] for r in rows]}


@store.handler()
async def ask(ctx: sessions.SessionContext, tag: str) -> dict[str, Any]:
    """A call that outlives its attempt: by its idempotency key, the next attempt gets its answer."""
    answer = await ctx.generic_call("Gate", "hold", tag, idempotency_key=f"{ctx.request.id}/ask")
    await ctx.db.execute("INSERT OR REPLACE INTO kv (k, v) VALUES ('ask', ?)", [answer])
    return {"answer": answer, "attempt": ctx.request.attempt}


@store.handler()
async def read_one(ctx: sessions.SessionContext, name: str) -> dict[str, Any]:
    try:
        value = await internal.read_signal(ctx, name, 0)
    except TerminalError as e:
        return {"failure": [e.status_code, e.message], "attempt": ctx.request.attempt}
    return {"value": value.decode() if value is not None else None, "attempt": ctx.request.attempt}


@store.handler()
async def signal_other(ctx: sessions.SessionContext, spec: list[str]) -> str:
    target, name, value = spec
    internal.send_signal(ctx, target, name, value.encode())
    await internal.flush(ctx)
    return "sent"


@store.handler()
async def signal_self(ctx: sessions.SessionContext) -> dict[str, Any]:
    internal.send_signal(ctx, ctx.request.id, "me", b"hello-me")
    value = await internal.read_signal(ctx, "me", 0)
    return {"value": value.decode() if value else None, "attempt": ctx.request.attempt}


@store.handler()
async def cancel_call(ctx: sessions.SessionContext, tag: str) -> str:
    """Awaits a call; a cancellation fails the await, and the handler records it before it gives up."""
    try:
        await ctx.generic_call("Gate", "hold", tag)
    except TerminalError as e:
        await ctx.db.execute("INSERT OR REPLACE INTO kv (k, v) VALUES (?, ?)", [f"cancelled:{tag}", name_of(e)])
        raise
    return "answered"


@store.handler()
async def wait_cancel(ctx: sessions.SessionContext, tag: str) -> str:
    """Waits on a signal that never comes: suspended; a cancellation wakes it, and the next attempt knows."""
    try:
        await internal.read_signal(ctx, f"never-{tag}", 0)
    except TerminalError as e:
        await ctx.db.execute(
            "INSERT OR REPLACE INTO kv (k, v) VALUES (?, ?)", [f"woken:{tag}", f"{name_of(e)}@{ctx.request.attempt}"]
        )
        raise
    return "not cancelled"


@store.handler()
async def carried(ctx: sessions.SessionContext, tag: str) -> dict[str, Any]:
    """Cancelled during work outside Restate: the next database call is refused, and wrote nothing."""
    await BOARD.outside(ctx, tag)
    first = await said(lambda: ctx.db.execute("INSERT INTO kv (k, v) VALUES (?, 'no')", [f"carried:{tag}"]))
    second = await said(lambda: ctx.db.execute("INSERT INTO kv (k, v) VALUES (?, 'yes')", [f"after:{tag}"]))
    rows = await ctx.db.values("SELECT k FROM kv WHERE k IN (?, ?) ORDER BY k", [f"carried:{tag}", f"after:{tag}"])
    return {"first": first, "second": second, "rows": [r[0] for r in rows]}


@store.handler(explicit_cancellation=True)
async def explicit(ctx: sessions.SessionContext, tag: str) -> dict[str, Any]:
    """Gets the cancellation only as ``cancelled()``; stops its own work, and ends normally."""
    BOARD.mark(f"explicit:{tag}")
    await internal.cancelled(ctx)
    await ctx.db.execute("INSERT OR REPLACE INTO kv (k, v) VALUES (?, 'stopped')", [f"explicit:{tag}"])
    return {"stopped": True, "attempt": ctx.request.attempt}


@store.handler()
async def retry_cancelled(ctx: sessions.SessionContext, tag: str) -> dict[str, Any]:
    """Cancelled during work outside Restate, then fails retryably: the retry gets the cancellation at its first
    call, and its next call works."""
    if ctx.request.attempt == 1:
        await BOARD.outside(ctx, tag)
        raise RuntimeError("fails after the cancellation")
    first = await said(lambda: ctx.db.execute("INSERT INTO kv (k, v) VALUES (?, 'no')", [f"first:{tag}"]))
    second = await said(lambda: ctx.db.execute("INSERT INTO kv (k, v) VALUES (?, 'yes')", [f"second:{tag}"]))
    return {"first": first, "second": second, "attempt": ctx.request.attempt}


@store.handler()
async def send_commit(ctx: sessions.SessionContext, tag: str) -> dict[str, Any]:
    """A row and a send in one commit, then a retryable crash: the next attempt finds the row, and sends nothing."""
    if await ctx.db.get("SELECT 1 AS x FROM kv WHERE k = ?", [f"sc:{tag}"]) is not None:
        return {"already": True, "attempt": ctx.request.attempt}
    async with ctx.db.transaction() as tx:
        await tx.execute("INSERT INTO kv (k, v) VALUES (?, '1')", [f"sc:{tag}"])
        tx.generic_send("Mail", "notify", f"{tag}:sc", key=tag)
    raise RuntimeError("crash right after the commit")


@store.handler()
async def inv_state(ctx: sessions.SessionContext) -> dict[str, Any]:
    """Invocation state across attempts: the first writes and fails retryably; the next reads, lists, clears."""
    st = internal.invocation_state(ctx)
    keys = await st.keys()
    if not keys:
        st.set("a", b"1")
        st.set("b", b"2")
        await internal.flush(ctx)
        raise RuntimeError("fail after writing invocation state")
    out: dict[str, Any] = {"keys": sorted(keys), "a": (await st.get("a") or b"").decode()}
    st.clear("a")
    out["after_clear"] = sorted(await st.keys())
    st.clear_all()
    out["after_clear_all"] = await st.keys()
    out["object_rows"] = await ctx.db.values("SELECT count(*) FROM kv WHERE k = 'a'")
    out["attempt"] = ctx.request.attempt
    return out


@store.handler()
async def fresh_state(ctx: sessions.SessionContext) -> list[str]:
    return await internal.invocation_state(ctx).keys()


@store.handler()
async def bad_id(ctx: sessions.SessionContext, tag: str) -> dict[str, Any]:
    """A malformed invocation id is a terminal error the handler catches, and the attempt goes on."""
    bad: Any = "no error"
    try:
        ctx.cancel("not-an-id")
    except TerminalError as e:
        bad = [e.status_code, "not an invocation id" in e.message]
    await ctx.db.execute("INSERT OR REPLACE INTO kv (k, v) VALUES (?, 'after')", [f"bad:{tag}"])
    return {"bad": bad, "after": await ctx.db.values("SELECT v FROM kv WHERE k = ?", [f"bad:{tag}"])}


@store.handler()
async def blocking(ctx: sessions.SessionContext, spec: dict[str, Any]) -> dict[str, Any]:
    """The first attempt blocks the event loop past the inactivity timeout, then calls the database, which the
    shutdown meanwhile ended: what user code sees of it."""
    tag, seconds = spec["tag"], spec["seconds"]
    await ctx.db.execute(
        "INSERT OR REPLACE INTO kv (k, v) VALUES (?, ?)", [f"blocking:{tag}", str(ctx.request.attempt)]
    )
    if ctx.request.attempt == 1:
        time.sleep(seconds)
        try:
            await ctx.db.execute("INSERT OR REPLACE INTO kv (k, v) VALUES (?, '1')", [f"blocking-after:{tag}"])
        except Exception as e:  # pylint: disable=broad-exception-caught
            BOARD.mark(f"blocking-user-saw:{tag}", type(e).__name__)
            raise
    return {"attempt": ctx.request.attempt}


APP = restate.app([gate, inventory, payments, mail, orders, ledger, store])


# --- The server


class Restate:
    """The container, seen from the test: ingress and admin over IPv4 loopback."""

    def __init__(self, ingress: str, admin: str) -> None:
        self.ingress = httpx2.Client(base_url=ingress, timeout=WAIT)
        self.admin = httpx2.Client(base_url=admin, timeout=WAIT)

    def call(self, service: str, key: str, handler: str, body: Any = None) -> Any:
        r = self.ingress.post(f"/{service}/{key}/{handler}", json=body)
        assert r.is_success, f"{service}/{key}/{handler}: {r.status_code} {r.text}"
        return r.json() if r.content else None

    def send(self, service: str, key: str, handler: str, body: Any = None) -> str:
        r = self.ingress.post(f"/{service}/{key}/{handler}/send", json=body)
        assert r.is_success, f"{service}/{key}/{handler}/send: {r.status_code} {r.text}"
        return r.json()["invocationId"]

    def result(self, invocation_id: str) -> tuple[int, Any]:
        """The invocation's result, once it is done: (HTTP status, JSON body or text)."""
        r = self.ingress.get(f"/restate/invocation/{invocation_id}/attach")
        try:
            return r.status_code, r.json()
        except ValueError:
            return r.status_code, r.text

    def resolve(self, gate_name: str, value: str) -> None:
        awakeable_id = BOARD.wait(f"gate:{gate_name}")
        r = self.ingress.post(f"/restate/awakeables/{awakeable_id}/resolve", json=value)
        assert r.is_success, r.text

    def cancel(self, invocation_id: str) -> None:
        r = self.admin.patch(f"/invocations/{invocation_id}/cancel")
        assert r.is_success, f"cancel {invocation_id}: {r.status_code} {r.text}"

    def signal(self, invocation_id: str, name: str, value: bytes) -> None:
        r = self.admin.post(
            f"/invocations/{invocation_id}/signals/{name}",
            content=value,
            headers={"content-type": "application/octet-stream"},
        )
        assert r.is_success, f"signal {invocation_id}: {r.status_code} {r.text}"

    def query(self, sql: str) -> list[dict[str, Any]]:
        r = self.admin.post("/query", json={"query": sql}, headers={"accept": "application/json"})
        assert r.is_success, r.text
        return r.json()["rows"]

    def status(self, invocation_id: str) -> Optional[str]:
        rows = self.query(f"SELECT status FROM sys_invocation WHERE id = '{invocation_id}'")
        return rows[0]["status"] if rows else None

    def wait_status(self, invocation_id: str, status: str) -> None:
        until(lambda: self.status(invocation_id) == status, f"{invocation_id} never {status}")


def until(check: Callable[[], bool], what: str, timeout: float = WAIT) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline, what
        time.sleep(0.1)


def settle() -> None:
    """Time for what must not happen to show up if it did: a send, an extra call."""
    time.sleep(1.5)


def delivered() -> None:
    """Time for a cancellation the admin API accepted to reach the running attempt (over loopback)."""
    time.sleep(1.0)


def new_tag() -> str:
    return uuid.uuid4().hex[:10]


@pytest.fixture(scope="module")
def rs():
    try:
        from testcontainers.core.docker_client import DockerClient  # type: ignore  # pylint: disable=import-outside-toplevel

        DockerClient().client.images.get(IMAGE)
    except Exception as e:  # pylint: disable=broad-exception-caught
        pytest.skip(f"no Docker, or no image {IMAGE}: {e}")

    from restate.harness import create_app_server, create_restate_container  # pylint: disable=import-outside-toplevel

    with create_restate_container(IMAGE, env=ENV) as container, create_app_server(APP) as uri:
        server = Restate(
            f"http://127.0.0.1:{container.get_exposed_port(8080)}",
            f"http://127.0.0.1:{container.get_exposed_port(9070)}",
        )
        r = server.admin.post("/deployments", json={"uri": uri})
        assert r.is_success, r.text
        yield server


# --- The protocol


def test_a_handler_commits_its_database_answers_and_a_view_reads_it(rs: Restate):
    key = new_tag()
    assert rs.call("Store", key, "put", ["a", "1"]) == 1
    assert rs.call("Store", key, "put", ["b", "2"]) == 2
    assert rs.call("Store", key, "put", ["a", "3"]) == 2
    assert rs.call("Store", key, "dump") == {"a": "3", "b": "2"}
    # Another key has a database of its own.
    assert rs.call("Store", new_tag(), "dump") == {}


def test_a_silent_attempt_is_restarted_and_runs_again_from_what_it_stored(rs: Restate):
    key = new_tag()
    out = rs.call("Store", key, "silent", 3 * INACTIVITY.total_seconds())
    # Nothing outstanding when the runtime closed for inactivity: a restart, from line 1, on what is stored.
    assert out["tries"] == 2
    assert out["attempt"] >= 2
    assert out["rows"] == ["try:1", "try:2"]


def test_a_call_that_outlives_its_attempt_is_answered_to_the_next_one(rs: Restate):
    key, tag = new_tag(), new_tag()
    BOARD.plans[f"hold:{tag}"] = "hold"
    inv = rs.send("Store", key, "ask", tag)
    BOARD.wait(f"gate:hold:{tag}")
    # Silent while its call is outstanding: suspended, not restarted.
    rs.wait_status(inv, "suspended")
    rs.resolve(f"hold:{tag}", "42")
    status, out = rs.result(inv)
    assert status == 200, out
    assert out["answer"] == "42"
    assert out["attempt"] >= 2
    # The next attempt reached the callee's invocation by the same idempotency key: one invocation, not two.
    assert len(BOARD.invocations_of(f"hold:{tag}")) == 1
    assert rs.call("Store", key, "dump") == {"ask": "42"}


def test_signals_suspend_a_reader_wake_it_and_are_sent_between_invocations(rs: Restate):
    # A read of a signal not there yet suspends the invocation; its arrival wakes it, with the value.
    reader = rs.send("Store", new_tag(), "read_one", "s")
    rs.wait_status(reader, "suspended")
    rs.signal(reader, "s", b"hello")
    status, out = rs.result(reader)
    assert (status, out["value"]) == (200, "hello"), out
    assert out["attempt"] >= 2

    # A signal sent by another session object's handler, while the reader waits.
    reader = rs.send("Store", new_tag(), "read_one", "t")
    rs.wait_status(reader, "suspended")
    assert rs.call("Store", new_tag(), "signal_other", [reader, "t", "from-other"]) == "sent"
    status, out = rs.result(reader)
    assert (status, out["value"]) == (200, "from-other"), out

    # A signal that arrived before the read answers it at once, in the same attempt.
    out = rs.call("Store", new_tag(), "signal_self")
    assert out == {"value": "hello-me", "attempt": 1}


def test_invocation_state_carries_progress_across_attempts_apart_from_the_object(rs: Restate):
    key = new_tag()
    out = rs.call("Store", key, "inv_state")
    assert out["keys"] == ["a", "b"]
    assert out["a"] == "1"
    assert out["after_clear"] == ["b"]
    assert out["after_clear_all"] == []
    assert out["object_rows"] == [[0]]
    assert out["attempt"] >= 2
    # A new invocation of the same key starts with none.
    assert rs.call("Store", key, "fresh_state") == []


def test_a_commit_and_its_send_go_together_and_a_retry_does_not_send_again(rs: Restate):
    key, tag = new_tag(), new_tag()
    out = rs.call("Store", key, "send_commit", tag)
    assert out["already"] is True
    assert out["attempt"] >= 2
    until(lambda: mails(tag) == ["sc"], f"sends: {mails(tag)}")
    settle()
    assert mails(tag) == ["sc"]
    assert rs.call("Store", key, "dump") == {f"sc:{tag}": "1"}


def test_a_malformed_invocation_id_is_a_terminal_error_the_handler_catches(rs: Restate):
    tag = new_tag()
    out = rs.call("Store", new_tag(), "bad_id", tag)
    code, says_why = out["bad"]
    assert isinstance(code, int) and says_why is True, out
    assert out["after"] == [["after"]]


def test_a_database_call_after_the_attempt_was_shut_down_is_not_an_error_of_user_code(rs: Restate):
    key, tag = new_tag(), new_tag()
    out = rs.call("Store", key, "blocking", {"tag": tag, "seconds": 2.5 * INACTIVITY.total_seconds()})
    # Restate closed for inactivity while the loop was blocked: the attempt ended, and the next one finished it.
    assert out["attempt"] >= 2
    # User code saw no error of its own. (The write after the block may land: sent before the SDK answered the
    # close, it crossed the shutdown, and is applied (D39); whether it does depends on the event loop's order.)
    assert f"blocking-user-saw:{tag}" not in BOARD.values, BOARD.values[f"blocking-user-saw:{tag}"]
    assert rs.call("Store", key, "dump")[f"blocking:{tag}"] == str(out["attempt"])


# --- Cancellation


def test_a_cancellation_cancels_the_call_under_way_and_fails_its_await(rs: Restate):
    key, tag = new_tag(), new_tag()
    BOARD.plans[f"hold:{tag}"] = "hold"
    inv = rs.send("Store", key, "cancel_call", tag)
    BOARD.wait(f"gate:hold:{tag}")
    rs.cancel(inv)
    status, out = rs.result(inv)
    assert status == 409, out
    # The handler saw the cancellation on its await, and could still write.
    assert rs.call("Store", key, "dump") == {f"cancelled:{tag}": "cancelled"}
    # The call it made was cancelled too.
    (callee,) = BOARD.invocations_of(f"hold:{tag}")
    until(lambda: rs.status(callee) == "completed", "the callee was never cancelled")
    status, out = rs.result(callee)
    assert status == 409, out


def test_a_suspended_invocation_wakes_on_its_cancellation_and_the_next_attempt_knows_it(rs: Restate):
    key, tag = new_tag(), new_tag()
    inv = rs.send("Store", key, "wait_cancel", tag)
    rs.wait_status(inv, "suspended")
    rs.cancel(inv)
    status, out = rs.result(inv)
    assert status == 409, out
    (woken,) = rs.call("Store", key, "dump").values()
    what, attempt = woken.split("@")
    assert what == "cancelled"
    assert int(attempt) >= 2


def test_a_cancellation_during_work_outside_restate_is_carried_to_the_next_database_call(rs: Restate):
    key, tag = new_tag(), new_tag()
    BOARD.holds.add(tag)
    inv = rs.send("Store", key, "carried", tag)
    BOARD.wait(f"outside:{tag}")
    rs.cancel(inv)
    delivered()
    BOARD.release(tag)
    status, out = rs.result(inv)
    assert status == 200, out
    # Refused before it began: it wrote nothing; the call after it works.
    assert out == {"first": "cancelled", "second": "ok", "rows": [f"after:{tag}"]}


def test_an_explicit_cancellation_only_resolves_cancelled_and_the_handler_ends_normally(rs: Restate):
    key, tag = new_tag(), new_tag()
    inv = rs.send("Store", key, "explicit", tag)
    BOARD.wait(f"explicit:{tag}")
    rs.cancel(inv)
    status, out = rs.result(inv)
    assert (status, out["stopped"]) == (200, True), out
    assert rs.call("Store", key, "dump") == {f"explicit:{tag}": "stopped"}


def test_a_retry_of_a_cancelled_invocation_fails_its_first_call_and_works_after_it(rs: Restate):
    key, tag = new_tag(), new_tag()
    BOARD.holds.add(tag)
    inv = rs.send("Store", key, "retry_cancelled", tag)
    BOARD.wait(f"outside:{tag}")
    rs.cancel(inv)
    delivered()
    BOARD.release(tag)
    status, out = rs.result(inv)
    assert status == 200, out
    assert out["first"] == "cancelled"
    assert out["second"] == "ok"
    assert out["attempt"] >= 2
    assert rs.call("Store", key, "dump") == {f"second:{tag}": "yes"}


# --- The saga


def saga_calls(order: str) -> list[str]:
    return BOARD.order({f"{h}:{order}" for h in ("reserve", "charge", "release", "refund")})


def test_saga_a_without_a_cancellation_reserves_and_charges_once_each(rs: Restate):
    key, order = new_tag(), new_tag()
    assert rs.call("Orders", key, "place", order) == "charged"
    assert saga_calls(order) == [f"reserve:{order}", f"charge:{order}"]
    assert rs.call("Orders", key, "order_of", order) == {"status": "charged", "undo": None}


def test_saga_b_cancelled_while_reserve_is_pending_releases(rs: Restate):
    key, order = new_tag(), new_tag()
    BOARD.plans[f"reserve:{order}"] = "hold"
    inv = rs.send("Orders", key, "place", order)
    BOARD.wait(f"gate:reserve:{order}")
    rs.cancel(inv)
    status, out = rs.result(inv)
    assert status == 409, out
    assert BOARD.values[f"caught:{order}"] == ["cancelled"]
    assert saga_calls(order) == [f"reserve:{order}", f"release:{order}"]
    assert rs.call("Orders", key, "order_of", order) == {"status": "compensated", "undo": "reserve"}


def test_saga_c_cancelled_while_charge_is_pending_refunds_then_releases(rs: Restate):
    key, order = new_tag(), new_tag()
    BOARD.plans[f"charge:{order}"] = "hold"
    inv = rs.send("Orders", key, "place", order)
    BOARD.wait(f"gate:charge:{order}")
    rs.cancel(inv)
    status, out = rs.result(inv)
    assert status == 409, out
    assert saga_calls(order) == [f"reserve:{order}", f"charge:{order}", f"refund:{order}", f"release:{order}"]
    assert rs.call("Orders", key, "order_of", order) == {"status": "compensated", "undo": "charge,reserve"}


def test_saga_e_cancelled_while_working_outside_restate_compensates_from_started(rs: Restate):
    key, order = new_tag(), new_tag()
    BOARD.holds.add(order)
    inv = rs.send("Orders", key, "place", order)
    BOARD.wait(f"outside:{order}")
    rs.cancel(inv)
    delivered()
    BOARD.release(order)
    status, out = rs.result(inv)
    assert status == 409, out
    # The next database call (recording "reserved") was refused: the order is still "started", so only the
    # reservation is undone, and charge never runs.
    assert BOARD.values[f"caught:{order}"] == ["cancelled"]
    assert saga_calls(order) == [f"reserve:{order}", f"release:{order}"]
    assert rs.call("Orders", key, "order_of", order) == {"status": "compensated", "undo": "reserve"}


def test_saga_f_a_crash_while_compensating_is_finished_by_the_retry_with_the_same_keys(rs: Restate):
    key, order = new_tag(), new_tag()
    BOARD.plans[f"charge:{order}"] = "hold"
    BOARD.once.add(f"crash:{order}")
    inv = rs.send("Orders", key, "place", order)
    BOARD.wait(f"gate:charge:{order}")
    rs.cancel(inv)
    status, out = rs.result(inv)
    assert status == 409, out
    # The crash ended the first attempt in the middle of compensating (after the refund). The retry got the
    # cancellation at its first await, found the saga compensating, and went on with the same list and the same
    # idempotency keys: one refund invocation, one release.
    assert f"crash:{order}" not in BOARD.once
    assert BOARD.values[f"caught:{order}"] == ["cancelled", "cancelled"]
    assert saga_calls(order) == [f"reserve:{order}", f"charge:{order}", f"refund:{order}", f"release:{order}"]
    assert rs.call("Orders", key, "order_of", order) == {"status": "compensated", "undo": "charge,reserve"}


def test_saga_g_a_step_that_fails_terminally_undoes_only_the_step_before_it(rs: Restate):
    key, order = new_tag(), new_tag()
    BOARD.plans[f"charge:{order}"] = "fail"
    status, out = rs.result(rs.send("Orders", key, "place", order))
    assert status == 422, out
    assert saga_calls(order) == [f"reserve:{order}", f"charge:{order}", f"release:{order}"]
    assert rs.call("Orders", key, "order_of", order) == {"status": "compensated", "undo": "reserve"}


def test_saga_h_shut_down_while_reserve_is_outstanding_resumes_with_the_same_key(rs: Restate):
    key, order = new_tag(), new_tag()
    BOARD.plans[f"reserve:{order}"] = "hold"
    inv = rs.send("Orders", key, "place", order)
    BOARD.wait(f"gate:reserve:{order}")
    rs.wait_status(inv, "suspended")
    rs.resolve(f"reserve:{order}", "reserved")
    status, out = rs.result(inv)
    assert (status, out) == (200, "charged")
    # The shutdown is not a cancellation: nothing compensated, and the one reservation was reached again.
    assert "cancelled" not in BOARD.values[f"caught:{order}"]
    assert saga_calls(order) == [f"reserve:{order}", f"charge:{order}"]
    assert rs.call("Orders", key, "order_of", order) == {"status": "charged", "undo": None}


# --- Transactions under a cancellation


def mails(tag: str) -> list[str]:
    """The bodies ``Mail/notify`` received for ``tag``, one per invocation."""
    prefix = f"mail:{tag}:"
    return sorted(n[len(prefix) :] for n, _ in BOARD.calls if n.startswith(prefix))


def test_tx_2_the_body_awaits_a_call_the_cancellation_cancels_it_and_the_transaction_rolls_back(rs: Restate):
    key, tag = new_tag(), new_tag()
    BOARD.plans[f"hold:{tag}"] = "hold"
    inv = rs.send("Ledger", key, "body_calls", {"tag": tag, "catches": False})
    BOARD.wait(f"gate:hold:{tag}")
    rs.cancel(inv)
    status, out = rs.result(inv)
    assert (status, out) == (200, "not reached,cancelled,ok")
    assert rs.call("Ledger", key, "rows_of") == ["after"]
    settle()
    assert mails(tag) == []


def test_tx_2b_the_body_catches_the_cancellation_and_the_transaction_commits_with_its_send(rs: Restate):
    key, tag = new_tag(), new_tag()
    BOARD.plans[f"hold:{tag}"] = "hold"
    inv = rs.send("Ledger", key, "body_calls", {"tag": tag, "catches": True})
    BOARD.wait(f"gate:hold:{tag}")
    rs.cancel(inv)
    status, out = rs.result(inv)
    assert (status, out) == (200, "cancelled,ok,ok")
    assert rs.call("Ledger", key, "rows_of") == ["tx", "after"]
    until(lambda: mails(tag) == ["tx"], f"sends: {mails(tag)}")
    settle()
    assert mails(tag) == ["tx"]


def test_tx_3_a_carried_cancellation_refuses_the_transaction_before_it_begins_and_the_next_commits(rs: Restate):
    key, tag = new_tag(), new_tag()
    BOARD.holds.add(tag)
    inv = rs.send("Ledger", key, "two", tag)
    BOARD.wait(f"outside:{tag}")
    rs.cancel(inv)
    delivered()
    BOARD.release(tag)
    status, out = rs.result(inv)
    assert (status, out) == (200, "cancelled,ok,ok")
    assert rs.call("Ledger", key, "rows_of") == ["second", "after"]
    until(lambda: mails(tag) == ["second"], f"sends: {mails(tag)}")
    settle()
    assert mails(tag) == ["second"]


def test_tx_5_a_body_that_raises_with_the_signal_arriving_during_it_commits_and_sends_nothing(rs: Restate):
    key, tag = new_tag(), new_tag()
    BOARD.holds.add(tag)
    inv = rs.send("Ledger", key, "throws", {"tag": tag, "where": "inside"})
    BOARD.wait(f"outside:{tag}")
    rs.cancel(inv)
    delivered()
    BOARD.release(tag)
    status, out = rs.result(inv)
    # The body's own error first; the one cancellation goes to the next await, which it refuses.
    assert (status, out) == (200, "ValueError,cancelled,ok")
    assert rs.call("Ledger", key, "rows_of") == []
    settle()
    assert mails(tag) == []


def test_tx_5b_a_body_that_raises_with_the_signal_carried_into_it_is_refused_before_it_begins(rs: Restate):
    key, tag = new_tag(), new_tag()
    BOARD.holds.add(tag)
    inv = rs.send("Ledger", key, "throws", {"tag": tag, "where": "before"})
    BOARD.wait(f"outside:{tag}")
    rs.cancel(inv)
    delivered()
    BOARD.release(tag)
    status, out = rs.result(inv)
    assert (status, out) == (200, "cancelled,ok,ok")
    assert rs.call("Ledger", key, "rows_of") == ["after"]
    settle()
    assert mails(tag) == []
