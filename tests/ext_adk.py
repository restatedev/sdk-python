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
"""ADK model callbacks around a journaled model call."""

from collections.abc import AsyncGenerator
from typing import get_type_hints
from unittest.mock import Mock

import pytest

from restate import RunOptions
from restate.serde import DefaultSerde, PydanticJsonSerde
from restate.server_context import ServerInvocationContext

pytest.importorskip("google.adk")

from google.adk.agents import LlmAgent  # noqa: E402
from google.adk.agents.callback_context import CallbackContext  # noqa: E402
from google.adk.apps import App  # noqa: E402
from google.adk.models.base_llm import BaseLlm  # noqa: E402
from google.adk.models.llm_request import LlmRequest  # noqa: E402
from google.adk.models.llm_response import LlmResponse  # noqa: E402
from google.adk.plugins import BasePlugin  # noqa: E402
from google.adk.runners import InMemoryRunner  # noqa: E402
from google.genai import types  # noqa: E402

from restate.ext.adk import RestatePlugin  # noqa: E402


@pytest.fixture
def anyio_backend():
    return "asyncio"


def reply(text: str) -> LlmResponse:
    return LlmResponse(content=types.Content(role="model", parts=[types.Part(text=text)]))


@pytest.mark.parametrize(
    "options",
    [RunOptions(), RunOptions(type_hint=LlmResponse), RunOptions(serde=PydanticJsonSerde(LlmResponse))],
    ids=["inferred", "type_hint", "serde"],
)
@pytest.mark.parametrize("replacement", [None, "plugin", "agent"])
async def test_after_model_callbacks_run_on_the_live_call_only(
    monkeypatch: pytest.MonkeyPatch, replacement: str | None, options: RunOptions
):
    calls: list[str] = []
    recorded: bytes | None = None

    async def run_typed(name, action, opts):
        # Read the recorded response back on both the first attempt and replay.
        nonlocal recorded
        assert name == "call LLM"
        serde = opts.serde
        if isinstance(serde, DefaultSerde):
            serde = serde.with_maybe_type(opts.type_hint or get_type_hints(action)["return"])
        if recorded is None:
            recorded = serde.serialize(await action())
        return serde.deserialize(recorded)

    ctx = Mock(spec=ServerInvocationContext, extension_data={}, run_typed=run_typed)
    monkeypatch.setattr("restate.ext.adk.plugin.current_context", lambda: ctx)

    class Model(BaseLlm):
        model: str = "local"

        async def generate_content_async(
            self, llm_request: LlmRequest, stream: bool = False
        ) -> AsyncGenerator[LlmResponse, None]:
            calls.append("model")
            response = reply("model")
            response.usage_metadata = types.GenerateContentResponseUsageMetadata(total_token_count=7)
            yield response

    class Observer(BasePlugin):
        async def after_model_callback(
            self, *, callback_context: CallbackContext, llm_response: LlmResponse
        ) -> LlmResponse | None:
            calls.append("plugin")
            assert llm_response.usage_metadata and llm_response.usage_metadata.total_token_count == 7
            if replacement is None:
                return None
            callback_context.state["tokens"] = llm_response.usage_metadata.total_token_count
            callback_context.actions.skip_summarization = True
            return reply("plugin") if replacement == "plugin" else None

    async def after(callback_context: CallbackContext, llm_response: LlmResponse) -> LlmResponse | None:
        calls.append("agent")
        return reply("agent") if replacement == "agent" else None

    agent = LlmAgent(name="assistant", model=Model(), after_model_callback=after)
    original_hint, original_serde = options.type_hint, options.serde
    app = App(name="example", root_agent=agent, plugins=[RestatePlugin(run_options=options), Observer("observer")])
    message = types.Content(role="user", parts=[types.Part(text="hello")])
    async with InMemoryRunner(app=app) as runner:
        for _ in range(2):
            session = await runner.session_service.create_session(app_name=app.name, user_id="user")
            events = [
                event async for event in runner.run_async(user_id="user", session_id=session.id, new_message=message)
            ]
            assert calls == (["model", "plugin"] if replacement == "plugin" else ["model", "plugin", "agent"])
            event = events[-1]
            assert event.content and event.content.parts and event.content.parts[0].text == (replacement or "model")
            assert event.usage_metadata and event.usage_metadata.total_token_count == 7
            if replacement is None:
                # A read-only observer leaves the original LlmResponse journal format intact.
                assert recorded is not None
                assert LlmResponse.model_validate_json(recorded).content == event.content
            else:
                assert event.actions.state_delta["tokens"] == 7
                assert event.actions.skip_summarization
    assert options.type_hint is original_hint and options.serde is original_serde
