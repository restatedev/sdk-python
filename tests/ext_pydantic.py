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
"""Exception propagation through the Pydantic AI model wrapper."""

from collections.abc import AsyncIterable
from unittest.mock import AsyncMock, patch

import pytest

from restate import RunOptions
from restate.exceptions import SdkInternalException, SuspendedException

pytest.importorskip("pydantic_ai")

from pydantic_ai import Agent, RunContext  # noqa: E402
from pydantic_ai.messages import AgentStreamEvent, ModelResponse  # noqa: E402
from pydantic_ai.models import ModelRequestParameters  # noqa: E402
from pydantic_ai.models.test import TestModel  # noqa: E402
from pydantic_ai.usage import RunUsage  # noqa: E402

from restate.ext.pydantic import RestateAgent, RestateModelWrapper  # noqa: E402


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def run_typed():
    with patch("restate.ext.pydantic._model.current_context") as current_context:
        current_context.return_value.run_typed = AsyncMock()
        yield current_context.return_value.run_typed


async def drain(_ctx: RunContext[object], events: AsyncIterable[AgentStreamEvent]) -> None:
    async for _ in events:
        pass


@pytest.mark.parametrize("streaming", [False, True], ids=["request", "request_stream"])
@pytest.mark.parametrize("error_type", [SuspendedException, SdkInternalException, RuntimeError])
async def test_agent_propagates_model_step_error(
    run_typed: AsyncMock, streaming: bool, error_type: type[BaseException]
):
    error = error_type()
    run_typed.side_effect = error
    agent = RestateAgent(Agent(TestModel()), event_stream_handler=drain if streaming else None)

    with pytest.raises(error_type) as raised:
        await agent.run("hello")

    assert raised.value is error
    assert [call.args[0] for call in run_typed.await_args_list] == ["Model stream call" if streaming else "Model call"]


async def test_request_stream_preserves_suspension_from_the_consumer(run_typed: AsyncMock):
    run_typed.return_value = ModelResponse(parts=[])
    model = RestateModelWrapper(TestModel(), RunOptions(), event_stream_handler=drain)
    ctx = RunContext(deps=None, model=model, usage=RunUsage())
    suspended = SuspendedException()

    with pytest.raises(SuspendedException) as raised:
        async with model.request_stream([], None, ModelRequestParameters(), ctx):
            raise suspended

    assert raised.value is suspended
