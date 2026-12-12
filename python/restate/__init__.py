#
#  Copyright (c) 2023-2024 - Restate Software, Inc., Restate GmbH
#
#  This file is part of the Restate SDK for Python,
#  which is released under the MIT license.
#
#  You can find a copy of the license in file LICENSE in the root
#  directory of this repository or package, or at
#  https://github.com/restatedev/sdk-typescript/blob/main/LICENSE
#
"""
Restate SDK for Python
"""

from contextlib import asynccontextmanager
import typing

from restate.server_types import RestateAppT
from restate.types import DEFAULT_RESTATE_IMAGE, HarnessEnvironment

from .service import Service
from .object import VirtualObject
from .workflow import Workflow

# types
from .context import Context, ObjectContext, ObjectSharedContext
from .context import WorkflowContext, WorkflowSharedContext
from .retry_policy import InvocationRetryPolicy
from .client_types import RestateClient, HttpError, RestateClientSendHandle

# pylint: disable=line-too-long
from .context import (
    DurablePromise,
    RestateDurableFuture,
    RestateDurableCallFuture,
    RestateDurableSleepFuture,
    ScopedContext,
    SendHandle,
    RunOptions,
)
from .entry_codec import JournalValueCodec, JournalValueCodecProvider
from .exceptions import TerminalError, SdkInternalBaseException, is_internal_exception
from .asyncio import as_completed, gather, wait_completed, select

from .endpoint import app
from .servable import Servable
from .connection import connect, with_connection, ConnectError
from .serving import serve

from .logging import getLogger, RestateLoggingFilter

try:
    from .harness import create_test_harness, simple_harness, test_harness  # type: ignore
except ImportError:
    # we don't have the appropriate dependencies installed

    # pylint: disable=unused-argument, redefined-outer-name
    @asynccontextmanager
    def create_test_harness(
        app: RestateAppT,
        follow_logs: bool = False,
        restate_image: str = DEFAULT_RESTATE_IMAGE,
        always_replay: bool = False,
        disable_retries: bool = False,
        journal_value_codec: typing.Optional[JournalValueCodec] = None,
    ) -> typing.AsyncGenerator[HarnessEnvironment, None]:
        """a dummy harness constructor to raise ImportError. Install restate-sdk[harness] to use this feature"""
        raise ImportError("Install restate-sdk[harness] to use this feature")

    @asynccontextmanager
    def simple_harness(
        service: Servable, *, restate_image: str = DEFAULT_RESTATE_IMAGE
    ) -> typing.AsyncIterator[RestateClient]:
        """Install restate-sdk[harness] to use this feature."""
        raise ImportError("Install restate-sdk[harness] to use this feature")

    @typing.no_type_check
    def test_harness(
        app: RestateAppT,
        follow_logs: bool = False,
        restate_image: str = DEFAULT_RESTATE_IMAGE,
        always_replay: bool = False,
        disable_retries: bool = False,
    ):
        """a dummy harness constructor to raise ImportError. Install restate-sdk[harness] to use this feature"""
        raise ImportError("Install restate-sdk[harness] to use this feature")  # type: ignore


try:
    from .client import create_client
except ImportError:
    # we don't have the appropriate dependencies installed

    @asynccontextmanager
    async def create_client(
        ingress: typing.Optional[str] = None,
        headers: typing.Optional[dict] = None,
        journal_value_codec: typing.Optional[JournalValueCodec] = None,
    ) -> typing.AsyncGenerator[RestateClient, None]:
        """a dummy client constructor to raise ImportError. Install restate-sdk[client] to use this feature"""
        raise ImportError("Install restate-sdk[client] to use this feature")
        yield  # type: ignore


__all__ = [
    "Service",
    "VirtualObject",
    "Workflow",
    "Context",
    "ObjectContext",
    "ObjectSharedContext",
    "WorkflowContext",
    "WorkflowSharedContext",
    "DurablePromise",
    "RestateDurableFuture",
    "RestateDurableCallFuture",
    "RestateDurableSleepFuture",
    "SendHandle",
    "ScopedContext",
    "RunOptions",
    "TerminalError",
    "JournalValueCodec",
    "JournalValueCodecProvider",
    "app",
    "Servable",
    "connect",
    "serve",
    "with_connection",
    "ConnectError",
    "create_test_harness",
    "simple_harness",
    "test_harness",
    "HarnessEnvironment",
    "gather",
    "as_completed",
    "wait_completed",
    "select",
    "logging",
    "RestateLoggingFilter",
    "InvocationRetryPolicy",
    "SdkInternalBaseException",
    "is_internal_exception",
    "getLogger",
    "RestateClient",
    "RestateClientSendHandle",
    "HttpError",
    "create_client",
]
