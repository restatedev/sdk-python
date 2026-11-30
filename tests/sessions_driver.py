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
"""A session object's attempt on the explicit recovery protocol, with Restate's side played by the shared core's fake
runtime (``sessions_wire``).

No server and no endpoint: the attempt runs through the object's runner, and a
real database over the object's state. Above all, where a cancellation lands.
Every cancel signal goes in at a point the test chooses, and what follows it
only once the attempt has acted on it: no test depends on how long anything takes.
"""

# pylint: disable=missing-function-docstring

import asyncio
from datetime import timedelta
import random
import typing
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest

from restate import TerminalError, sessions
from restate.sessions import _driver, internal
from restate.sessions._object import HEAD_KEY
from sessions_wire import TYPE, RestateSide, output_of, run  # pylint: disable=import-error


@pytest.fixture
def anyio_backend():
    return "asyncio"


pytestmark = [pytest.mark.anyio]


@pytest.fixture(autouse=True, params=["vm", "python"])
def store(request, monkeypatch):
    """Each test runs on both stores: the VM's, which the extension reads and writes directly, and the Python store
    over the context's state commands, which an endpoint with a journal codec uses."""
    if request.param == "python":
        monkeypatch.setattr(_driver.VmHost, "vm", property(lambda self: None))
    return request.param


class Gate:
    """Where a handler waits for the test: ``wait`` tells the test the handler is there, and returns once it opens."""

    def __init__(self) -> None:
        self.reached = asyncio.Event()
        self.opened = asyncio.Event()
        self.seen: list[str] = []
        """What a handler reports from where it cannot return it: its cleanup, say."""

    async def wait(self) -> None:
        self.reached.set()
        await self.opened.wait()


_gates: list[Gate] = []


@pytest.fixture
def gate() -> Iterator[Gate]:
    """The test's ``Gate``, which its handler reaches with ``gate_of()``."""
    made = Gate()
    _gates.append(made)
    yield made
    _gates.remove(made)


def gate_of() -> Gate:
    return _gates[-1]


async def cancel_at(gate_: Gate, side: RestateSide) -> None:
    """Once the handler waits at ``gate_``, Restate cancels the invocation; once the attempt has acted on that, the
    handler goes on. Nothing the handler awaits is pending, so the cancellation is carried."""
    await gate_.reached.wait()
    await side.cancel()
    gate_.opened.set()


async def run_cancelling_at(gate_: Gate, handler_name: str, side: RestateSide) -> None:
    """``run`` the handler, with Restate cancelling the invocation as the handler reaches ``gate_``."""
    cancelling = asyncio.ensure_future(cancel_at(gate_, side))
    try:
        await run(notes, handler_name, side)
    finally:
        cancelling.cancel()
    assert side.signalled_at is not None, "the handler never reached the gate"


async def said(step: Callable[[], Awaitable[Any]]) -> str:
    """How ``step`` ended: ``ok``, ``cancelled``, or the name of what else it failed with."""
    try:
        await step()
        return "ok"
    except TerminalError as error:
        if error.status_code == 409 and error.message == "cancelled":
            return "cancelled"
        return type(error).__name__
    except Exception as error:  # pylint: disable=broad-exception-caught
        return type(error).__name__


async def ended_with(step: Callable[[], Awaitable[Any]]) -> str:
    """As ``said``, and the attempt's end too, which is not an ``Exception``."""
    try:
        return await said(step)
    except BaseException as error:  # pylint: disable=broad-exception-caught
        return type(error).__name__


def call(ctx: sessions.SessionContext, key: str = "a") -> Awaitable[Any]:
    """A call of Restate, which the harness answers with its input, ``"A"``; never, to key ``k``."""
    return ctx.generic_call("Callee", "echo", "A", key=key)


notes = sessions.SessionObject("Notes", migrations=["CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)"])


def insert(ctx: sessions.SessionContext, body: str = "x") -> Callable[[], Awaitable[Any]]:
    """A call of the database: one statement, which commits."""
    return lambda: ctx.db.execute("INSERT INTO notes (body) VALUES (?)", [body])


@notes.handler()
async def add(ctx: sessions.SessionContext, body: str) -> int:
    await ctx.db.execute("INSERT INTO notes (body) VALUES (?)", [body])
    row = await ctx.db.get("SELECT count(*) AS n FROM notes")
    assert row is not None
    return typing.cast(int, row["n"])


@notes.handler()
async def commits(ctx: sessions.SessionContext) -> str:
    """Commits, and says what its failure was if it did not."""
    outcome = await said(insert(ctx))
    return "committed" if outcome == "ok" else outcome


@notes.handler()
async def works_alone(ctx: sessions.SessionContext, kept: bool) -> str:
    """Works outside Restate, with nothing of Restate's outstanding, in ``ctx.working`` or not, until the test lets it go
    on."""
    if kept:
        async with ctx.working():
            await gate_of().wait()
    else:
        await gate_of().wait()
    return "done"


@notes.handler(inactivity_timeout=timedelta(seconds=0.06))
async def works_alone_timed(ctx: sessions.SessionContext, kept: bool) -> str:
    """``works_alone``, with an inactivity timeout of its own: 60 ms, so a heartbeat every 20 ms."""
    return await works_alone(ctx, kept)


timed = sessions.SessionObject("Timed", inactivity_timeout=timedelta(seconds=0.06))
"""An object with an inactivity timeout of its own, which its handlers inherit."""


@timed.handler()
async def works_alone_inherited(ctx: sessions.SessionContext, kept: bool) -> str:
    """``works_alone``, with the object's inactivity timeout: 60 ms, so a heartbeat every 20 ms."""
    return await works_alone(ctx, kept)


@notes.handler()
async def works_after_silence(ctx: sessions.SessionContext, args: list[float]) -> str:
    """Is silent for ``args[0]`` seconds, then works in ``ctx.working`` (in ``args[1]`` scopes that follow one another
    at once, if more than one) until the test lets it go on. Tells the gate when it started."""
    silence, scopes = args[0], int(args[1])
    gate_of().seen.append(str(asyncio.get_running_loop().time()))
    await asyncio.sleep(silence)
    if scopes > 1:
        for _ in range(scopes):
            async with ctx.working():
                pass
        await gate_of().wait()
    else:
        async with ctx.working():
            await gate_of().wait()
    return "done"


@notes.handler()
async def scopes_then_waits(ctx: sessions.SessionContext, scopes: int) -> str:
    """Opens and closes ``scopes`` scopes of ``ctx.working`` back to back (the database opens one a statement), then
    waits outside Restate, in no scope, until the test lets it go on."""
    for _ in range(scopes):
        async with ctx.working():
            await asyncio.sleep(0)
    await gate_of().wait()
    return "done"


@notes.handler()
async def works_beside_a_call(ctx: sessions.SessionContext, how: str) -> str:
    """Waits for a call that is never answered, working meanwhile: in ``ctx.working`` (``kept``), in an annotation
    (``annotated``), or neither."""
    pending = asyncio.ensure_future(ctx.generic_call("Callee", "echo", "A", key="k"))
    annotation = internal.annotate(ctx, "tool") if how == "annotated" else None
    if how == "kept":
        async with ctx.working():
            await gate_of().wait()
    else:
        await gate_of().wait()
    if annotation is not None:
        annotation.end()
    pending.cancel()
    return "done"


@notes.handler()
async def commit_then_reads(ctx: sessions.SessionContext) -> str:
    """A commit, a wait outside Restate where the test cancels the invocation, then two reads: of pages the commit left
    in the session, so they ask Restate nothing."""
    commit = await said(insert(ctx, "a"))
    await gate_of().wait()

    def read() -> Awaitable[Any]:
        return ctx.db.get("SELECT count(*) AS n FROM notes")

    return f"{commit},{await said(read)},{await said(read)}"


@notes.handler()
async def commit_then_call(ctx: sessions.SessionContext) -> str:
    """A commit, then a call: which of the two a cancellation failed."""
    commit = await said(insert(ctx))
    return f"{commit},{await said(lambda: call(ctx))}"


@notes.handler()
async def twice(ctx: sessions.SessionContext) -> str:
    """Two commits, each reporting whether it failed and how."""
    return f"{await said(insert(ctx))},{await said(insert(ctx))}"


@notes.handler()
async def three_times(ctx: sessions.SessionContext) -> str:
    """Three commits, each reporting whether it failed and how."""
    return f"{await said(insert(ctx))},{await said(insert(ctx))},{await said(insert(ctx))}"


@notes.handler()
async def two_commits(ctx: sessions.SessionContext) -> str:
    """A commit, a wait outside Restate where the test cancels the invocation, then a transaction with a send of its
    own: sends are made in the commit's atomic group, after its writes and before its wait."""
    first = await said(insert(ctx, "a"))
    await gate_of().wait()

    async def transaction() -> None:
        async with ctx.db.transaction() as tx:
            gate_of().seen.append("body")
            await tx.execute("INSERT INTO notes (body) VALUES (?)", ["b"])
            tx.generic_send("Shipping", "ship", "b", key="b")

    return f"{first},{await said(transaction)}"


@notes.handler()
async def sending_transaction_then_insert(ctx: sessions.SessionContext) -> str:
    """A transaction with a send, made in its commit's atomic group, then a commit."""

    async def transaction() -> None:
        async with ctx.db.transaction() as tx:
            await tx.execute("INSERT INTO notes (body) VALUES (?)", ["t"])
            tx.generic_send("Shipping", "ship", "t", key="t")

    return f"{await said(transaction)},{await said(insert(ctx))}"


AUDIT = internal.Schema("audit", ["CREATE TABLE audit (what TEXT NOT NULL)"])


@notes.handler()
async def ensures_twice(ctx: sessions.SessionContext) -> str:
    """A library's schema, ensured twice: applying it is a call of the database the handler asked for."""
    return f"{await said(lambda: AUDIT.ensure(ctx.db))},{await said(lambda: AUDIT.ensure(ctx.db))}"


@notes.handler()
async def call_twice(ctx: sessions.SessionContext) -> str:
    """Two calls of Restate: a carried cancellation has to reach the call's result, not its invocation id."""

    async def once() -> str:
        try:
            return str(await call(ctx))
        except TerminalError as error:
            return "cancelled" if error.status_code == 409 and error.message == "cancelled" else type(error).__name__

    return f"{await once()},{await once()}"


@notes.handler()
async def send_then_call(ctx: sessions.SessionContext) -> str:
    """A send first, which makes an invocation id and nothing else: it must not swallow the carried cancellation
    that the call after it is owed."""
    ctx.generic_send("Callee", "echo", "S", key="a")
    try:
        return str(await call(ctx))
    except TerminalError as error:
        return "cancelled" if error.status_code == 409 and error.message == "cancelled" else type(error).__name__


@notes.handler()
async def call_then_twice(ctx: sessions.SessionContext) -> str:
    """A call Restate never answers, then two commits."""
    return f"{await said(lambda: call(ctx, 'k'))},{await said(insert(ctx))},{await said(insert(ctx))}"


@notes.handler()
async def unanswered_call(ctx: sessions.SessionContext) -> str:
    """A call Restate never answers."""
    return await said(lambda: call(ctx, "k"))


@notes.handler(explicit_cancellation=True)
async def explicitly(ctx: sessions.SessionContext) -> str:
    """A commit, a call and a commit, in a handler that takes cancellations itself."""
    return f"{await said(insert(ctx))},{await said(lambda: call(ctx))},{await said(insert(ctx))}"


@notes.handler()
async def gathers(ctx: sessions.SessionContext) -> str:
    """A call and a commit at once, then a commit."""
    both = await asyncio.gather(said(lambda: call(ctx)), said(insert(ctx)))
    return f"{','.join(both)},{await said(insert(ctx))}"


@notes.view()
async def counts(ctx: sessions.ViewContext) -> str:
    """Two reads of a view."""

    def read() -> Awaitable[Any]:
        return ctx.db.get("SELECT count(*) AS n FROM notes")

    return f"{await said(read)},{await said(read)}"


@notes.handler()
async def other_database(ctx: sessions.SessionContext) -> str:
    """Two calls of another database of the key, then one of the object's own."""
    other = internal.database(ctx.db, "other")

    def create() -> Awaitable[Any]:
        return other.execute("CREATE TABLE IF NOT EXISTS t (x)")

    return f"{await said(create)},{await said(create)},{await said(insert(ctx))}"


BULK_ROWS = 40


def bulk_rows(seed: int) -> list[str]:
    """About 160 KiB of rows that do not compress, the same for each ``seed``: enough to make a commit checkpoint."""
    rows = random.Random(seed)
    return [rows.randbytes(2000).hex() for _ in range(BULK_ROWS)]


@notes.handler()
async def bulks_then_twice(ctx: sessions.SessionContext) -> str:
    """Three bulk commits, then two commits.

    The third bulk commit checkpoints and then lists the state's keys, to delete the packs no checkpoint needs any
    more: where that falls follows from the shared core's checkpoint thresholds, which the test checks.
    """
    statement = f"INSERT INTO notes (body) VALUES {', '.join(['(?)'] * BULK_ROWS)}"

    def bulk(seed: int) -> Callable[[], Awaitable[Any]]:
        return lambda: ctx.db.execute(statement, bulk_rows(seed))

    bulks = [await said(bulk(1)), await said(bulk(2)), await said(bulk(3))]
    return f"{','.join(bulks)},{await said(insert(ctx))},{await said(insert(ctx))}"


@notes.handler()
async def cleans_up_after_its_end(ctx: sessions.SessionContext) -> str:
    """A commit, then a wait outside Restate that the attempt's end stops; the cleanup calls the database and Restate,
    and reports how each ended."""
    await said(insert(ctx, "a"))
    seen = gate_of().seen
    try:
        await gate_of().wait()
    except asyncio.CancelledError:
        seen.append(await ended_with(insert(ctx, "b")))
        seen.append(await ended_with(lambda: call(ctx)))
        raise
    return "not ended"


def acked(side: RestateSide) -> int:
    """How many of the attempt's actions asked to be told they are stored: a commit each (or a flush), on either
    store."""
    return sum(1 for m in side.sent() if m.is_commit)


def describe(side: RestateSide) -> str:
    """What the attempt wrote, as message types in order (``!`` for an action that wants its result): for a failure's
    message."""
    return " ".join(f"{m.type:#06x}{'!' if m.is_action and m.wants_result else ''}" for m in side.sent())


def acked_after_signal(side: RestateSide) -> int:
    """How many of the actions the attempt wrote after the cancel signal went in asked to be told they are stored."""
    assert side.signalled_at is not None, f"no cancel signal went in: {describe(side)}"
    return sum(1 for m in side.sent()[side.signalled_at :] if m.is_commit)


def types_after_signal(side: RestateSide) -> list[int]:
    """The types of what the attempt wrote after the cancel signal went in."""
    assert side.signalled_at is not None, f"no cancel signal went in: {describe(side)}"
    return [m.type for m in side.sent()[side.signalled_at :]]


async def seeded(key: str) -> dict[str, bytes]:
    """The state an earlier invocation of ``key`` left: its schema is applied.

    On a key never written, the first commit of an attempt is the schema's, made as the session opens, and it is
    that one ``cancel_on_commit`` would land on. After this, it is the handler's own.
    """
    side = RestateSide()
    side.start(key, "seed")
    await run(notes, "add", side)
    assert output_of(side.sent()) == 1, describe(side)
    return side.state


async def test_runs_a_handler_commits_its_database_and_answers():
    side = RestateSide()
    side.start("k1", "first")
    await run(notes, "add", side)
    assert side.head is not None and side.head["status"] == 200
    assert side.ended
    sent = side.sent()
    assert output_of(sent) == 1
    assert sent[-1].type == TYPE.end
    assert HEAD_KEY in side.state


async def test_reads_the_state_beyond_the_head_on_the_wire_and_reads_back_what_it_wrote(store: str):
    # Restate preloads the head alone; the rest of the state is read on the wire. A key this process never opened
    # has no pages cached, so the read goes to Restate.
    side = RestateSide(await seeded(f"kl-seed-{store}"))
    side.start(f"kl-{store}", "second")
    await run(notes, "add", side)
    assert output_of(side.sent()) == 2, describe(side)
    assert side.reads > 0, describe(side)


async def test_a_cancellation_that_lands_on_a_commit_in_flight_is_delivered_once_to_the_await_after_it():
    # One signal, and the handler sees one cancellation: the commit under way runs to its end, and the call after
    # it fails.
    side = RestateSide(await seeded("k6"), cancel_on_commit=True)
    side.start("k6", None)
    await run(notes, "commit_then_call", side)
    assert output_of(side.sent()) == "ok,cancelled", describe(side)
    # The premise: the attempt made one commit, the handler's, so that is the one the signal landed on.
    assert acked(side) == 1, describe(side)


async def test_a_cancellation_does_not_fail_a_commit_already_under_way_its_head_is_out_and_it_lands():
    # The signal arrives while the commit waits for the ack of its head write. The commit runs to its end and says
    # so; the cancellation is owed to the handler's next await, and this handler has none.
    side = RestateSide(await seeded("k5"), cancel_on_commit=True)
    side.start("k5", None)
    await run(notes, "commits", side)
    assert output_of(side.sent()) == "committed", describe(side)
    assert HEAD_KEY in side.state
    # The premise: the attempt made one commit, the handler's, so that is the one the signal landed on.
    assert acked(side) == 1, describe(side)
    # And what it committed is there to read: the seed's row, and this one.
    after = RestateSide(side.state)
    after.start("k5", "third")
    await run(notes, "add", after)
    assert output_of(after.sent()) == 3, describe(after)


async def test_a_cancellation_that_lands_on_a_sending_commit_goes_to_the_await_after_it():
    # The signal lands on the transaction's commit, which made its send in its atomic group: the transaction
    # reports what it did, and the cancellation goes to the next call of the database.
    side = RestateSide(await seeded("kb"), cancel_on_commit=True)
    side.start("kb", None)
    await run(notes, "sending_transaction_then_insert", side)
    assert output_of(side.sent()) == "ok,cancelled", describe(side)
    # The premise: the signal went in, and the transaction's send went out, inside its commit.
    assert side.signalled_at is not None, describe(side)
    assert [s.input for s in side.sends] == ['"t"'], describe(side)
    assert any(member.type == TYPE.call for m in side.sent() if m.is_commit for member in m.members()), describe(side)


async def test_a_cancellation_that_fails_a_call_it_finds_waiting_is_not_carried_as_well():
    # The signal arrives with the call waiting for its result: the call fails, and that was the cancellation. The
    # calls of the database after it succeed.
    side = RestateSide(cancel_on_call="after_id")
    side.start("ka", None)
    await run(notes, "call_then_twice", side)
    assert output_of(side.sent()) == "cancelled,ok,ok", describe(side)
    assert TYPE.cancel_invocation in types_after_signal(side), describe(side)


async def test_a_handler_with_explicit_cancellation_gets_no_carried_cancellation():
    side = RestateSide(cancel_at_start=True)
    side.start("kx", None)
    await run(notes, "explicitly", side)
    assert output_of(side.sent()) == "ok,ok,ok", describe(side)


async def test_a_cancellation_does_not_fail_the_read_of_the_state_it_finds_waiting(store: str):
    # The signal arrives while the session's read of the state waits for Restate (on the VM's store, in Rust):
    # the read is the open's, which the handler's first call waits for. The read and the call run to their end; the
    # cancellation goes to the next call.
    side = RestateSide(await seeded(f"kd-seed-{store}"), cancel_on_read=1)
    side.start(f"kd-{store}", None)
    await run(notes, "three_times", side)
    assert output_of(side.sent()) == "ok,cancelled,ok", describe(side)
    assert side.signalled_at is not None, f"no read went to Restate: {describe(side)}"


async def test_a_cancellation_does_not_fail_the_listing_of_the_state_keys_it_finds_waiting(store: str):
    # The third bulk commit lists the state's keys after it checkpoints. The signal arrives while the listing waits
    # for Restate (on the VM's store, in Rust): the call runs to its end, and the next call gets the cancellation.
    side = RestateSide(cancel_on_keys=True)
    side.start(f"kk-{store}", None)
    await run(notes, "bulks_then_twice", side)
    # The premise: the keys were listed after the third bulk commit, with the open's commit of the schema, four
    # commits in all, before the listing.
    assert side.signalled_at is not None, f"the state's keys were never listed: {describe(side)}"
    assert acked(side) - acked_after_signal(side) == 4, f"the listing came after another commit: {describe(side)}"
    assert output_of(side.sent()) == "ok,ok,ok,cancelled,ok", describe(side)
    # The listing ran to its end, and the session went on: after the signal, the one commit is the last call's.
    assert acked_after_signal(side) == 1, describe(side)


async def test_a_call_whose_invocation_id_comes_after_the_cancellation_is_cancelled_once_it_comes():
    # The signal arrives before the call's invocation id: the call is cancelled as the id comes, before the handler
    # ends. The cancel command names the id, so it went out after the id came.
    side = RestateSide(cancel_on_call="before_id")
    side.start("ki", None)
    await run(notes, "unanswered_call", side)
    sent = side.sent()
    assert output_of(sent) == "cancelled", describe(side)
    types = [m.type for m in sent]
    assert TYPE.cancel_invocation in types, describe(side)
    cancel = types.index(TYPE.cancel_invocation)
    assert cancel < types.index(TYPE.end), describe(side)
    assert sent[cancel].text_of(1) == side.calls[0].invocation_id, describe(side)


async def test_a_call_whose_invocation_id_came_before_the_cancellation_is_cancelled():
    side = RestateSide(cancel_on_call="after_id")
    side.start("kj", None)
    await run(notes, "unanswered_call", side)
    sent = side.sent()
    assert output_of(sent) == "cancelled", describe(side)
    types = [m.type for m in sent]
    assert TYPE.cancel_invocation in types, describe(side)
    cancel = types.index(TYPE.cancel_invocation)
    assert cancel < types.index(TYPE.end), describe(side)
    assert sent[cancel].text_of(1) == side.calls[0].invocation_id, describe(side)


async def test_once_the_attempt_has_ended_a_carried_cancellation_is_not_delivered():
    # The signal arrives during the handler's local work, and Restate shuts the attempt down. The handler's cleanup
    # calls its database and Restate: each fails with the attempt's end, as it does without the signal, and not with
    # the cancellation, which the next attempt gets.
    async def cleanup_saw(cancelled: bool, key: str) -> list[str]:
        made = Gate()
        _gates.append(made)
        try:
            side = RestateSide()
            side.start(key, None)

            async def end() -> None:
                await made.reached.wait()
                if cancelled:
                    await side.cancel()
                side.shut_down()

            ending = asyncio.ensure_future(end())
            try:
                await run(notes, "cleans_up_after_its_end", side)
            finally:
                ending.cancel()
            assert not cancelled or side.signalled_at is not None, describe(side)
            return made.seen
        finally:
            _gates.remove(made)

    without = await cleanup_saw(False, "kf1")
    with_signal = await cleanup_saw(True, "kf2")
    assert len(without) == 2 and without[1] == "SuspendedException", without
    assert with_signal == without, f"with the signal: {with_signal}; without: {without}"


async def test_a_carried_cancellation_goes_to_the_first_of_a_call_and_a_commit_made_at_once():
    # ``gather`` starts its steps in order: the call is made first, and takes the carry as it makes its result's
    # future; the commit after it runs.
    side = RestateSide(cancel_at_start=True)
    side.start("kg", None)
    await run(notes, "gathers", side)
    assert output_of(side.sent()) == "cancelled,ok,ok", describe(side)


async def test_a_view_takes_a_carried_cancellation_at_its_first_read():
    side = RestateSide(await seeded("kv"), cancel_at_start=True)
    side.start("kv", None)
    await run(notes, "counts", side)
    assert output_of(side.sent()) == "cancelled,ok", describe(side)


async def test_another_database_of_the_key_takes_a_carried_cancellation_as_the_objects_own_does():
    side = RestateSide(cancel_at_start=True)
    side.start("ko", None)
    await run(notes, "other_database", side)
    assert output_of(side.sent()) == "cancelled,ok,ok", describe(side)


async def test_a_retry_of_a_cancelled_invocation_fails_its_first_call_and_works_after_it():
    # The cancel signal is among the earlier attempts' entries, so the VM knows before the handler starts and
    # nothing is in flight to fail: the cancellation is carried to the handler's first call.
    side = RestateSide(cancel_at_start=True)
    side.start("k7", None)
    await run(notes, "twice", side)
    assert output_of(side.sent()) == "cancelled,ok", describe(side)


async def test_a_schema_the_handler_ensures_takes_a_carried_cancellation_as_its_statements_do():
    side = RestateSide(cancel_at_start=True)
    side.start("ke", None)
    await run(notes, "ensures_twice", side)
    assert output_of(side.sent()) == "cancelled,ok", describe(side)


def heartbeats(side: RestateSide) -> int:
    """How many times the attempt told Restate that it makes progress."""
    return sum(1 for m in side.sent() if m.type == TYPE.heartbeat)


async def beats_while_at(gate_: Gate, handler: str, side: RestateSide) -> int:
    """Run ``handler`` until it waits at ``gate_``, leave it there for ten heartbeat intervals, then let it end.

    Returns the heartbeats it sent while it waited there.
    """
    running = asyncio.ensure_future(run(notes, handler, side))
    await gate_.reached.wait()
    before = heartbeats(side)
    await asyncio.sleep(10 * _driver.heartbeat_interval())
    during = heartbeats(side) - before
    gate_.opened.set()
    await running
    return during


@pytest.fixture
def quick_heartbeats(monkeypatch) -> None:
    monkeypatch.setenv("RESTATE_SESSIONS_HEARTBEAT", "20")


async def test_an_attempt_does_not_heartbeat_outside_working(gate: Gate, quick_heartbeats: None):
    # Suspension is the default: Restate shuts down an attempt it heard nothing from for its inactivity timeout, and
    # starts the next when what it waits for answers (or at once, if nothing).
    side = RestateSide()
    side.start("kh1", False)
    assert await beats_while_at(gate, "works_alone", side) == 0, describe(side)
    assert output_of(side.sent()) == "done", describe(side)


async def test_an_attempt_heartbeats_in_working(gate: Gate, quick_heartbeats: None):
    # A model request, say: the next attempt would make it again, and never get past it.
    side = RestateSide()
    side.start("kh2", True)
    assert await beats_while_at(gate, "works_alone", side) >= 3, describe(side)
    assert output_of(side.sent()) == "done", describe(side)


async def test_an_attempt_heartbeats_in_working_beside_an_outstanding_answer(gate: Gate, quick_heartbeats: None):
    # Work beside a call it waits for: a model's request beside a tool's call, say.
    side = RestateSide()
    side.start("kh3", "kept")
    assert await beats_while_at(gate, "works_beside_a_call", side) >= 3, describe(side)


async def test_an_attempt_does_not_heartbeat_while_it_waits_on_restate_outside_working(
    gate: Gate, quick_heartbeats: None
):
    # A wait of days for an approval holds no process.
    side = RestateSide()
    side.start("kh4", "neither")
    assert await beats_while_at(gate, "works_beside_a_call", side) == 0, describe(side)


async def test_an_open_annotation_is_a_trace_and_keeps_nothing_alive(gate: Gate, quick_heartbeats: None):
    side = RestateSide()
    side.start("kh5", "annotated")
    assert await beats_while_at(gate, "works_beside_a_call", side) == 0, describe(side)


class Scheduling:
    """What the driver schedules for its heartbeats while a test runs: the tasks it creates, and the timers it arms."""

    def __init__(self) -> None:
        self.tasks = 0
        self.timers = 0


@pytest.fixture
async def scheduling(monkeypatch) -> typing.AsyncIterator[Scheduling]:
    loop = asyncio.get_running_loop()
    seen = Scheduling()
    previous = loop.get_task_factory()
    arm = loop.call_at

    def factory(loop_: asyncio.AbstractEventLoop, coro: Any, **kwargs: Any) -> asyncio.Future[Any]:
        if "heartbeat" in getattr(coro, "__qualname__", ""):
            seen.tasks += 1
        if previous is not None:
            return previous(loop_, coro, **kwargs)
        return asyncio.Task(coro, loop=loop_, **kwargs)

    def call_at(when: float, callback: Callable[..., Any], *args: Any, **kwargs: Any) -> asyncio.TimerHandle:
        if "beat" in getattr(callback, "__name__", ""):
            seen.timers += 1
        return arm(when, callback, *args, **kwargs)

    loop.set_task_factory(factory)
    monkeypatch.setattr(loop, "call_at", call_at)
    try:
        yield seen
    finally:
        loop.set_task_factory(previous)


@pytest.fixture
def slow_heartbeats(monkeypatch) -> None:
    # Long enough that the scopes all close before the first beat is due.
    monkeypatch.setenv("RESTATE_SESSIONS_HEARTBEAT", "200")


async def idle_after_scopes(gate_: Gate, side: RestateSide, scheduling: Scheduling) -> tuple[int, int, int]:
    """Run ``scopes_then_waits``, leave it waiting outside any scope for ten heartbeat intervals, then let it end.

    Returns the heartbeats it sent, and the tasks and timers it created, up to the end of that wait (the end of the
    attempt opens scopes of the database's own).
    """
    running = asyncio.ensure_future(run(notes, "scopes_then_waits", side))
    await gate_.reached.wait()
    await asyncio.sleep(10 * _driver.heartbeat_interval())
    seen = (heartbeats(side), scheduling.tasks, scheduling.timers)
    gate_.opened.set()
    await running
    return seen


async def test_scopes_that_follow_one_another_share_one_timer(
    gate: Gate, slow_heartbeats: None, scheduling: Scheduling
):
    # The database opens a scope for each statement: none of them starts and cancels a task or a timer of its own.
    side = RestateSide()
    side.start("kt1", 50)
    beats, tasks, timers = await idle_after_scopes(gate, side, scheduling)
    assert (tasks, timers) == (0, 1), describe(side)
    assert beats == 0, describe(side)
    assert output_of(side.sent()) == "done", describe(side)


async def test_after_the_last_scope_closed_nothing_beats_and_nothing_is_left_running(
    gate: Gate, slow_heartbeats: None, scheduling: Scheduling
):
    side = RestateSide()
    side.start("kt2", 5)
    # Ten intervals after the scopes closed: the timer fired once, found no scope open, and was not armed again.
    beats, tasks, timers = await idle_after_scopes(gate, side, scheduling)
    assert (beats, tasks, timers) == (0, 0, 1), describe(side)


async def test_a_scope_opened_part_way_into_an_interval_of_silence_beats_when_the_silence_reaches_the_interval(
    gate: Gate, monkeypatch
):
    # Silent for 0.3 s of a 0.4 s interval, then working: the first beat is due at 0.4 s of silence, not 0.4 s after
    # the scope opened (0.7 s), or Restate may hear nothing for nearly two intervals.
    monkeypatch.setenv("RESTATE_SESSIONS_HEARTBEAT", "400")
    side = RestateSide()
    side.start("kt5", [0.3, 1])
    running = asyncio.ensure_future(run(notes, "works_after_silence", side))
    await gate.reached.wait()
    started = float(gate.seen[0])
    await asyncio.sleep(max(0.0, started + 0.55 - asyncio.get_running_loop().time()))
    beats = heartbeats(side)
    gate.opened.set()
    await running
    assert beats == 1, describe(side)


async def test_scopes_opened_together_after_a_long_silence_send_one_heartbeat(gate: Gate, monkeypatch):
    monkeypatch.setenv("RESTATE_SESSIONS_HEARTBEAT", "200")
    side = RestateSide()
    side.start("kt6", [0.3, 3])
    running = asyncio.ensure_future(run(notes, "works_after_silence", side))
    await gate.reached.wait()
    # The scopes closed at once; the timer of the run fires after an interval, finds none open, and sends nothing.
    await asyncio.sleep(0.1)
    beats = heartbeats(side)
    gate.opened.set()
    await running
    assert beats == 1, describe(side)


@pytest.mark.parametrize("value", ["", "abc", "0", "-5", "nan", "inf", "1_0", "1e999"])
def test_an_invalid_heartbeat_setting_is_a_third_of_the_inactivity_timeout(monkeypatch, value: str):
    monkeypatch.setenv("RESTATE_SESSIONS_HEARTBEAT", value)
    assert _driver.heartbeat_interval() == 20.0
    assert _driver.heartbeat_interval(timedelta(seconds=9)) == 3.0


@pytest.mark.parametrize("value,seconds", [("20", 0.02), ("1500", 1.5), (" 250 ", 0.25), ("0.5", 0.0005)])
def test_the_heartbeat_setting_is_in_milliseconds(monkeypatch, value: str, seconds: float):
    monkeypatch.setenv("RESTATE_SESSIONS_HEARTBEAT", value)
    assert _driver.heartbeat_interval() == seconds


def test_an_unset_heartbeat_setting_is_a_third_of_the_inactivity_timeout(monkeypatch):
    monkeypatch.delenv("RESTATE_SESSIONS_HEARTBEAT", raising=False)
    # Unset, the timeout is Restate's default: a minute.
    assert _driver.heartbeat_interval() == 20.0
    assert _driver.heartbeat_interval(timedelta(seconds=9)) == 3.0
    assert _driver.heartbeat_interval(timedelta(0)) == 20.0


def test_the_heartbeat_setting_overrides_the_inactivity_timeout(monkeypatch):
    monkeypatch.setenv("RESTATE_SESSIONS_HEARTBEAT", "750")
    assert _driver.heartbeat_interval(timedelta(seconds=9)) == 0.75


async def test_the_heartbeat_setting_sets_the_interval_of_an_attempt(gate: Gate, monkeypatch):
    monkeypatch.setenv("RESTATE_SESSIONS_HEARTBEAT", "20")
    side = RestateSide()
    side.start("kt3", True)
    # The interval is 20 ms from the environment, not the 20 s default.
    running = asyncio.ensure_future(run(notes, "works_alone", side))
    await gate.reached.wait()
    await asyncio.sleep(0.4)
    gate.opened.set()
    await running
    assert heartbeats(side) >= 3, describe(side)


async def test_a_handler_heartbeats_every_third_of_its_objects_inactivity_timeout(gate: Gate, monkeypatch):
    monkeypatch.delenv("RESTATE_SESSIONS_HEARTBEAT", raising=False)
    side = RestateSide()
    side.start("kt7", True)
    running = asyncio.ensure_future(run(timed, "works_alone_inherited", side))
    await gate.reached.wait()
    await asyncio.sleep(0.2)
    gate.opened.set()
    await running
    assert heartbeats(side) >= 3, describe(side)


async def test_a_heartbeat_setting_that_is_invalid_leaves_a_third_of_the_handlers_inactivity_timeout(
    gate: Gate, monkeypatch
):
    monkeypatch.setenv("RESTATE_SESSIONS_HEARTBEAT", "soon")
    side = RestateSide()
    side.start("kt4", True)
    # The handler's timeout is 60 ms: a heartbeat every 20 ms, not the 20 s of the default minute.
    running = asyncio.ensure_future(run(notes, "works_alone_timed", side))
    await gate.reached.wait()
    await asyncio.sleep(0.2)
    gate.opened.set()
    await running
    assert heartbeats(side) >= 3, describe(side)


async def test_a_read_that_asks_restate_nothing_sees_a_carried_cancellation_too_once(gate: Gate):
    # A read of pages the session holds is answered without a wait on Restate, so a cancellation delivered at the
    # store's waits had nothing to land on. It is delivered where the handler calls.
    side = RestateSide()
    side.start("kr", None)
    await run_cancelling_at(gate, "commit_then_reads", side)
    assert output_of(side.sent()) == "ok,cancelled,ok", describe(side)
    # The premise: the reads after the signal asked Restate for nothing.
    assert types_after_signal(side) == [TYPE.end], describe(side)


async def test_a_carried_cancellation_fails_the_next_call_of_the_database_before_it_writes_or_sends_anything(
    gate: Gate,
):
    # A call that fails with the cancellation did nothing: the cancellation is delivered where the handler calls,
    # before the call issues a command.
    side = RestateSide()
    side.start("kc", None)
    await run_cancelling_at(gate, "two_commits", side)
    sent = side.sent()
    assert output_of(sent) == "ok,cancelled", describe(side)
    # The transaction failed before its body ran.
    assert not gate.seen, gate.seen
    # What came after the signal went in: the handler's end, and before it no action at all.
    after = [t for t in types_after_signal(side) if 0x0400 <= t < 0x8000 or t == TYPE.end]
    assert after == [TYPE.end], f"the cancelled transaction issued actions: {describe(side)}"
    # Its sends are made inside the commit's group: none went out.
    assert side.sends == [], "the cancelled transaction's sends went out"


async def test_a_retrys_carried_cancellation_fails_the_calls_result_not_the_id_it_makes_first():
    # A call makes the invocation id's future before the result's. A carry the id took would let the call run to
    # completion and the handler see its result: the cancellation lost.
    side = RestateSide(cancel_at_start=True)
    side.start("k8", None)
    await run(notes, "call_twice", side)
    assert output_of(side.sent()) == "cancelled,A", describe(side)


async def test_a_send_does_not_swallow_the_cancellation_the_call_after_it_is_owed():
    side = RestateSide(cancel_at_start=True)
    side.start("k9", None)
    await run(notes, "send_then_call", side)
    assert output_of(side.sent()) == "cancelled", describe(side)
