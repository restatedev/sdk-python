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
"""Ingress sends expose the HTTP status alongside the invocation ID."""

import httpx2
import pytest

import restate
from restate.client import Client


@pytest.fixture(scope="session")
def anyio_backend():
    return "asyncio"


service = restate.Service("echo")
obj = restate.VirtualObject("echo-object")
workflow = restate.Workflow("echo-workflow")


@service.handler()
async def text(ctx: restate.Context, value: str) -> str:
    return value


@obj.handler()
async def keyed(ctx: restate.ObjectContext, value: str) -> str:
    return value


@workflow.main()
async def run(ctx: restate.WorkflowContext, value: str) -> str:
    return value


@pytest.mark.anyio
@pytest.mark.parametrize("status_code", [200, 202])
@pytest.mark.parametrize("scope", [None, "scope"])
async def test_send_handle_preserves_http_status(status_code: int, scope: str | None):
    def respond(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(status_code, json={"invocationId": "inv_123", "status": "Accepted"})

    async with httpx2.AsyncClient(base_url="http://restate.test", transport=httpx2.MockTransport(respond)) as http:
        client = Client(http)
        bound = client.scope(scope) if scope is not None else client
        handles = [
            await bound.service_send(text, "hello"),
            await bound.object_send(keyed, "key", "hello"),
            await bound.workflow_send(run, "key", "hello"),
            await client.generic_send("echo", "text", b'"hello"', scope=scope),
        ]

    for handle in handles:
        assert handle.invocation_id == "inv_123"
        assert handle.status_code == status_code
