#
#  Copyright (c) 2023-2025 - Restate Software, Inc., Restate GmbH
#
#  This file is part of the Restate SDK for Python,
#  which is released under the MIT license.
#
#  You can find a copy of the license in file LICENSE in the root
#  directory of this repository or package, or at
#  https://github.com/restatedev/sdk-typescript/blob/main/LICENSE
#
"""
ADK plugin implementation for restate.
"""

from dataclasses import replace
from typing import Optional, Any, cast

import restate
from google.genai import types
from pydantic import Field

from google.adk.agents import BaseAgent, LlmAgent
from google.adk.agents.callback_context import CallbackContext
from google.adk.agents.invocation_context import InvocationContext
from google.adk.events.event import Event
from google.adk.events.event_actions import EventActions
from google.adk.flows.llm_flows.core._finalizer import handle_after_model_callback
from google.adk.plugins import BasePlugin
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.models import LLMRegistry
from google.adk.models.base_llm import BaseLlm
from google.adk.flows.llm_flows.functions import generate_client_function_call_id
from restate.ext.adk import RestateSessionService

from restate.extensions import current_context

from restate.ext.turnstile import Turnstile
from restate.serde import PydanticJsonSerde
from restate.server_context import clear_extension_data, get_extension_data, set_extension_data


def _create_turnstile(s: LlmResponse) -> Turnstile:
    ids = _get_function_call_ids(s)
    turnstile = Turnstile(ids)
    return turnstile


def _invocation_extension_key(invocation_id: str) -> str:
    return "adk_" + invocation_id


class PluginState:
    def __init__(self, model: BaseLlm):
        self.model = model
        self.turnstile: Turnstile = Turnstile([])

    def __close__(self):
        """Clean up resources."""
        self.turnstile.cancel_all()

    @staticmethod
    def create(invocation_id: str, model: BaseLlm, ctx: restate.Context) -> None:
        extension_key = _invocation_extension_key(invocation_id)
        state = PluginState(model)
        set_extension_data(ctx, extension_key, state)

    @staticmethod
    def clear(invocation_id: str) -> None:
        ctx = current_context()
        if ctx is None:
            raise RuntimeError(
                "No Restate context found, the restate plugin must be used from within a restate handler."
            )
        extension_key = _invocation_extension_key(invocation_id)
        clear_extension_data(ctx, extension_key)

    @staticmethod
    def from_context(invocation_id: str, ctx: restate.Context | None = None) -> "PluginState":
        if ctx is None:
            ctx = current_context()
        if ctx is None:
            raise RuntimeError(
                "No Restate context found, the restate plugin must be used from within a restate handler."
            )
        extension_key = _invocation_extension_key(invocation_id)
        state: PluginState | None = get_extension_data(ctx, extension_key)
        if state is None:
            raise RuntimeError(
                "No RestatePlugin state found, the restate plugin must be used from within a restate handler."
            )
        return state


class _ModelResponse(LlmResponse):
    """A journaled response, including any actions requested by after-model callbacks."""

    callback_actions: EventActions | None = Field(default=None, exclude_if=lambda actions: actions is None)


class RestatePlugin(BasePlugin):
    """A plugin to integrate Restate with the ADK framework.

    After-model callbacks run inside the journaled model call. Replaying a
    completed call restores its response and actions without running the
    callbacks again. A failed attempt can retry the model and its callbacks.
    """

    def __init__(self, *, run_options: restate.RunOptions | None = None):
        super().__init__(name="restate_plugin")
        options = run_options if run_options is not None else restate.RunOptions()
        # Explicit LlmResponse decoders must also accept the optional callback actions.
        if type(options.serde) is PydanticJsonSerde and options.serde.model is LlmResponse:
            options = replace(options, serde=PydanticJsonSerde(_ModelResponse))
        elif options.type_hint is LlmResponse:
            options = replace(options, type_hint=_ModelResponse)
        self._run_options = options

    async def before_agent_callback(
        self, *, agent: BaseAgent, callback_context: CallbackContext
    ) -> Optional[types.Content]:
        if not isinstance(agent, LlmAgent):
            raise restate.TerminalError("RestatePlugin only supports LlmAgent agents.")
        ctx = current_context()  # Ensure we have a Restate context
        if ctx is None:
            raise restate.TerminalError(
                """No Restate context found for RestatePlugin.
            Ensure that the agent is invoked within a restate handler and,
            using a ```with restate_overrides(ctx):``` block. around your agent use."""
            )

        model = agent.model if isinstance(agent.model, BaseLlm) else LLMRegistry.new_llm(agent.model)
        PluginState.create(callback_context.invocation_id, model, ctx)
        return None

    async def after_agent_callback(
        self, *, agent: BaseAgent, callback_context: CallbackContext
    ) -> Optional[types.Content]:
        PluginState.clear(callback_context.invocation_id)
        return None

    async def after_run_callback(self, *, invocation_context: InvocationContext) -> None:
        if isinstance(invocation_context.session_service, RestateSessionService):
            restate_session_service = cast(RestateSessionService, invocation_context.session_service)
            await restate_session_service.flush_session_state(invocation_context.session)

    async def before_model_callback(
        self, *, callback_context: CallbackContext, llm_request: LlmRequest
    ) -> Optional[LlmResponse]:
        ctx = current_context()  # Ensure we have a Restate context
        if ctx is None:
            raise restate.TerminalError(
                """No Restate context found for RestatePlugin.
            Ensure that the agent is invoked within a restate handler and,
            using a ```with restate_overrides(ctx):``` block. around your agent use."""
            )
        state = PluginState.from_context(callback_context.invocation_id, ctx)
        model = state.model
        response = await _generate_content_async(ctx, self._run_options, model, llm_request, callback_context)
        turnstile = _create_turnstile(response)
        state.turnstile = turnstile
        return response

    async def before_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
    ) -> Optional[dict]:
        id = tool_context.function_call_id
        assert id is not None, "Function call ID is required for tool invocation."

        turnstile = PluginState.from_context(tool_context.invocation_id).turnstile
        await turnstile.wait_for(id)
        return None

    async def after_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        result: dict,
    ) -> Optional[dict]:
        id = tool_context.function_call_id
        assert id is not None, "Function call ID is required for tool invocation."
        turnstile = PluginState.from_context(tool_context.invocation_id).turnstile
        turnstile.allow_next_after(id)

        return None

    async def on_tool_error_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        error: Exception,
    ) -> Optional[dict]:
        id = tool_context.function_call_id
        assert id is not None, "Function call ID is required for tool invocation."
        turnstile = PluginState.from_context(tool_context.invocation_id).turnstile
        turnstile.cancel_all_after(id)
        return None


def _get_function_call_ids(s: LlmResponse) -> list[str]:
    ids = []
    if s.content and s.content.parts:
        for part in s.content.parts:
            if part.function_call:
                if part.function_call.id:
                    ids.append(part.function_call.id)
    return ids


def _generate_client_function_call_id(s: LlmResponse) -> None:
    """Generate client function call IDs for function calls in the LlmResponse.
    It is important for the function call IDs to be stable across retries, as they
    are used to correlate function call results with their invocations.
    """
    if s.content and s.content.parts:
        for part in s.content.parts:
            if part.function_call:
                if not part.function_call.id:
                    id = generate_client_function_call_id()
                    part.function_call.id = id


async def _generate_content_async(
    ctx: restate.Context,
    run_options: restate.RunOptions,
    model: BaseLlm,
    llm_request: LlmRequest,
    callback_context: CallbackContext,
) -> LlmResponse:
    """Generate content using Restate's context."""

    async def call_llm() -> _ModelResponse:
        a_gen = model.generate_content_async(llm_request, stream=False)
        try:
            result = await anext(a_gen)
        finally:
            await a_gen.aclose()

        # ADK skips after-model callbacks when a before-model plugin supplies the response.
        # Run ADK's callback chain here so replay doesn't report the same model usage again.
        event = Event(actions=callback_context.actions)
        replacement = await handle_after_model_callback(callback_context.get_invocation_context(), result, event)
        response = _ModelResponse.model_validate(replacement or result, from_attributes=True)
        if event.actions != EventActions():
            response.callback_actions = event.actions
        _generate_client_function_call_id(response)
        return response

    response = await ctx.run_typed("call LLM", call_llm, run_options)
    if isinstance(response, _ModelResponse) and response.callback_actions is not None:
        # State keeps a reference to the event's delta. Update it in place on replay.
        callback_context.state.update(response.callback_actions.state_delta)
        actions = callback_context.actions
        for name in EventActions.model_fields:
            if name != "state_delta":
                setattr(actions, name, getattr(response.callback_actions, name))
    return response
