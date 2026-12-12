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
"""Invocation targets reported by the regular and session contexts."""

import asyncio

import pytest

import restate
from restate import sessions
from restate.context import Request
from sessions_wire import V8, RestateSide  # pylint: disable=import-error


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "service, handler, key",
    [
        ("Greeter", "hello", None),
        ("Counter", "increment", "a/b"),
        ("Payment", "run", "order-1"),
        ("Notes", "write", "alice"),
        ("Notes", "read", "bob"),
    ],
)
async def test_request_reports_the_registered_target(service, handler, key):
    greeter = restate.Service("Greeter")
    counter = restate.VirtualObject("Counter")
    payment = restate.Workflow("Payment")
    notes = sessions.SessionObject("Notes")
    seen: list[Request] = []

    @greeter.handler(name="hello")
    async def greet(ctx: restate.Context):
        seen.append(ctx.request())

    @counter.handler()
    async def increment(ctx: restate.ObjectContext):
        seen.append(ctx.request())

    @payment.main()
    async def run(ctx: restate.WorkflowContext):
        seen.append(ctx.request())

    @notes.handler(name="write")
    async def add(ctx: sessions.SessionContext):
        seen.append(ctx.request)

    @notes.view
    async def read(ctx: sessions.ViewContext):
        seen.append(ctx.request)

    app = restate.app([greeter, counter, payment, notes])
    side = RestateSide()
    side.start(key or "", None)
    scope = {
        "type": "http",
        "method": "POST",
        "http_version": "2",
        "path": f"/invoke/{service}/{handler}",
        "headers": [(b"content-type", V8.encode())],
    }
    await asyncio.gather(app(scope, side.receive, side.send), side.settle())

    [request] = seen
    assert request.id == "inv_test"
    assert request.target is not None
    assert (request.target.service, request.target.handler, request.target.key) == (service, handler, key)
