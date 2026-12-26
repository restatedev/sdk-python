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
import json

import pytest

import restate
from restate.discovery import compute_discovery_json
from restate.endpoint import Endpoint
from restate.handler import invoke_handler
from restate.serde import JsonSerde


@pytest.mark.parametrize("factory", [restate.Service, restate.VirtualObject, restate.Workflow])
async def test_reused_handler_decorator_keeps_signatures_separate(factory):
    pytest.importorskip("pydantic")
    from pydantic import BaseModel

    class Lookup(BaseModel):
        sku: str

    class Update(Lookup):
        quantity: int

    service = factory("Inventory")
    register = service.handler()

    @register
    async def lookup(ctx, item: Lookup) -> str:
        return item.sku

    @register
    async def update(ctx, item: Update) -> Update:
        return item

    body = b'{"sku":"A","quantity":4}'
    assert json.loads(await invoke_handler(service.handlers["update"], None, body)) == json.loads(body)
    assert json.loads(await invoke_handler(service.handlers["lookup"], None, b'{"sku":"A"}')) == "A"

    manifest = json.loads(compute_discovery_json(Endpoint().bind(service), 5, "bidi"))
    handlers = {h["name"]: h for h in manifest["services"][0]["handlers"]}
    assert handlers["lookup"]["input"]["jsonSchema"]["title"] == "Lookup"
    assert handlers["lookup"]["output"]["jsonSchema"]["type"] == "string"
    assert handlers["update"]["input"]["jsonSchema"]["title"] == "Update"
    assert handlers["update"]["output"]["jsonSchema"]["title"] == "Update"


@pytest.mark.parametrize("factory", [restate.Service, restate.VirtualObject, restate.Workflow])
def test_reused_handler_decorator_preserves_explicit_serdes(factory):
    service = factory("Echo")
    decoder, encoder = JsonSerde[str](), JsonSerde[str]()
    register = service.handler(input_serde=decoder, output_serde=encoder)

    @register
    async def first(ctx, value: str) -> str:
        return value

    @register
    async def second(ctx, value: str) -> str:
        return value

    first_io = service.handlers["first"].handler_io
    second_io = service.handlers["second"].handler_io
    assert first_io is not second_io
    for handler_io in (first_io, second_io):
        assert handler_io.input_serde is decoder
        assert handler_io.output_serde is encoder


def test_service_rejects_duplicate_handler_name():
    service = restate.Service("Greeter")

    @service.handler("greet")
    async def first(ctx: restate.Context) -> str:
        return "first"

    with pytest.raises(ValueError, match="Handler greet already exists in Greeter"):

        @service.handler("greet")
        async def second(ctx: restate.Context) -> str:
            return "second"


def test_virtual_object_rejects_duplicate_handler_name():
    obj = restate.VirtualObject("Counter")

    @obj.handler("add")
    async def first(ctx: restate.ObjectContext) -> int:
        return 1

    with pytest.raises(ValueError, match="Handler add already exists in Counter"):

        @obj.handler("add")
        async def second(ctx: restate.ObjectContext) -> int:
            return 2


def test_workflow_rejects_duplicate_handler_name():
    workflow = restate.Workflow("Signup")

    @workflow.main("run")
    async def run(ctx: restate.WorkflowContext) -> str:
        return "run"

    with pytest.raises(ValueError, match="Handler run already exists in Signup"):

        @workflow.handler("run")
        async def other(ctx: restate.WorkflowSharedContext) -> str:
            return "other"
