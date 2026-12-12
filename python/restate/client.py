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
This is a basic remote client for the Restate service.
"""

from datetime import timedelta
import urllib.parse

import httpx2
import typing
from contextlib import asynccontextmanager

from .client_types import RestateClient, RestateClientSendHandle, RestateScopedClient, HttpError

from .context import HandlerType
from .entry_codec import JournalValueCodec
from .serde import BytesSerde, JsonSerde, Serde
from .handler import handler_from_callable

I = typing.TypeVar("I")
O = typing.TypeVar("O")


TIMEOUT = httpx2.Timeout(None, connect=10.0)
"""The timeouts of ``create_client``'s requests: none for the answer, which comes when the handler is done
(an agent's, when its model is), and 10 seconds to connect."""


def _segment(fragment: str) -> str:
    """Return ``fragment`` as one segment of a URL path: percent-encoded, ``/`` included.

    A segment of only dots, such as ``.`` or ``..``, is encoded too, or the URL would drop it (or the one before it).
    """
    encoded = urllib.parse.quote(fragment, safe="")
    return encoded if encoded.strip(".") else encoded.replace(".", "%2E")


class Client(RestateClient):
    """
    A basic client for connecting to the Restate service.
    """

    def __init__(
        self,
        client: httpx2.AsyncClient,
        headers: typing.Optional[typing.Dict[str, str]] = None,
        journal_codec: typing.Optional[JournalValueCodec] = None,
    ):
        self.headers = headers or {}
        self.client = client
        self.journal_codec = journal_codec

    def scope(self, scope: str) -> RestateScopedClient:
        return ScopedClient(self, scope)

    async def do_call(
        self,
        tpe: HandlerType[I, O],
        parameter: I,
        key: typing.Optional[str] = None,
        send_delay: typing.Optional[timedelta] = None,
        send: bool = False,
        idempotency_key: str | None = None,
        headers: typing.Dict[str, str] | None = None,
        force_json_output: bool = False,
        scope: str | None = None,
        limit_key: str | None = None,
    ) -> O:
        """Make an RPC call to the given handler"""
        target_handler = handler_from_callable(tpe)
        input_serde = target_handler.handler_io.input_serde
        input_type = target_handler.handler_io.input_type

        if input_type is not None and input_type.is_void:
            content_type = None
        elif "*" in target_handler.handler_io.accept:
            # A wildcard doesn't identify a concrete request type. Keep the existing default.
            content_type = target_handler.handler_io.content_type
        else:
            content_type = target_handler.handler_io.accept

        headers = dict(headers) if headers is not None else {}
        if content_type is not None and not any(name.lower() == "content-type" for name in headers):
            headers["Content-Type"] = content_type

        service = target_handler.service_tag.name
        handler = target_handler.name
        output_serde = target_handler.handler_io.output_serde if force_json_output is False else JsonSerde()

        return await self.do_raw_call(
            service=service,
            handler=handler,
            input_param=parameter,
            input_serde=input_serde,
            output_serde=output_serde,
            key=key,
            send_delay=send_delay,
            send=send,
            idempotency_key=idempotency_key,
            headers=headers,
            scope=scope,
            limit_key=limit_key,
        )

    async def do_raw_call(
        self,
        service: str,
        handler: str,
        input_param: I,
        input_serde: Serde[I],
        output_serde: Serde[O],
        key: typing.Optional[str] = None,
        send_delay: typing.Optional[timedelta] = None,
        send: bool = False,
        idempotency_key: str | None = None,
        headers: typing.Dict[str, str] | None = None,
        scope: str | None = None,
        limit_key: str | None = None,
    ) -> O:
        """Make an RPC call to the given handler"""
        parameter = input_serde.serialize(input_param)
        if self.journal_codec is not None:
            parameter = self.journal_codec.encode(parameter)
        if headers is not None:
            headers_kvs = list(headers.items())
        else:
            headers_kvs = []
        if send_delay is not None:
            ms = int(send_delay.total_seconds() * 1000)
        else:
            ms = None

        res = await self.post(
            service=service,
            handler=handler,
            send=send,
            content=parameter,
            headers=headers_kvs,
            key=key,
            delay=ms,
            idempotency_key=idempotency_key,
            scope=scope,
            limit_key=limit_key,
        )
        # A send returns the invocation-id envelope, not a codec'd payload, so skip decode for it.
        if not send and self.journal_codec is not None:
            res = await self.journal_codec.decode(res)
        return output_serde.deserialize(res)  # type: ignore

    async def post(
        self,
        /,
        service: str,
        handler: str,
        send: bool,
        content: bytes,
        headers: typing.List[typing.Tuple[(str, str)]] | None = None,
        key: str | None = None,
        delay: int | None = None,
        idempotency_key: str | None = None,
        scope: str | None = None,
        limit_key: str | None = None,
    ) -> bytes:
        """
        Send a POST request to the Restate service.
        """
        # Each fragment percent-encoded, "/" too: a key such as "a/b" or "a?b" is one segment of the path.
        service, handler = _segment(service), _segment(handler)
        if scope is not None:
            # Scoped invocations use the dedicated ingress path:
            #   restate/scope/{scope}/call/{service}[/{key}]/{handler}
            #   restate/scope/{scope}/send/{service}[/{key}]/{handler}
            verb = "send" if send else "call"
            endpoint = f"restate/scope/{_segment(scope)}/{verb}/{service}"
            if key:
                endpoint += f"/{_segment(key)}"
            endpoint += f"/{handler}"
            if send and delay is not None:
                endpoint = endpoint + f"?delay={delay}"
        else:
            endpoint = service
            if key:
                endpoint += f"/{_segment(key)}"
            endpoint += f"/{handler}"
            if send:
                endpoint += "/send"
                if delay is not None:
                    endpoint = endpoint + f"?delay={delay}"
        dict_headers = dict(headers) if headers is not None else {}
        if idempotency_key is not None:
            dict_headers["Idempotency-Key"] = idempotency_key
        if limit_key is not None:
            dict_headers["x-restate-limit-key"] = limit_key
        res = await self.client.post(endpoint, headers=dict_headers, content=content)
        if res.status_code >= 400:
            raise HttpError(res.status_code, res.reason_phrase, res.text)
        return res.content

    @typing.final
    async def service_call(
        self,
        tpe: HandlerType[I, O],
        arg: I,
        idempotency_key: str | None = None,
        headers: typing.Dict[str, str] | None = None,
    ) -> O:
        coro = await self.do_call(tpe, arg, idempotency_key=idempotency_key, headers=headers)
        return coro

    async def service_send(
        self,
        tpe: HandlerType[I, O],
        arg: I,
        send_delay: typing.Optional[timedelta] = None,
        idempotency_key: str | None = None,
        headers: typing.Dict[str, str] | None = None,
    ) -> RestateClientSendHandle:
        send_handle = await self.do_call(
            tpe,
            parameter=arg,
            send=True,
            send_delay=send_delay,
            idempotency_key=idempotency_key,
            headers=headers,
            force_json_output=True,
        )

        send = typing.cast(typing.Dict[str, str], send_handle)

        return RestateClientSendHandle(send.get("invocationId", ""), 200)  # TODO: verify

    async def object_call(
        self,
        tpe: HandlerType[I, O],
        key: str,
        arg: I,
        idempotency_key: str | None = None,
        headers: typing.Dict[str, str] | None = None,
    ) -> O:
        coro = await self.do_call(tpe, arg, key, idempotency_key=idempotency_key, headers=headers)
        return coro

    async def object_send(
        self,
        tpe: HandlerType[I, O],
        key: str,
        arg: I,
        send_delay: typing.Optional[timedelta] = None,
        idempotency_key: str | None = None,
        headers: typing.Dict[str, str] | None = None,
    ) -> RestateClientSendHandle:
        send_handle = await self.do_call(
            tpe,
            parameter=arg,
            key=key,
            send=True,
            send_delay=send_delay,
            idempotency_key=idempotency_key,
            headers=headers,
            force_json_output=True,
        )

        send = typing.cast(typing.Dict[str, str], send_handle)

        return RestateClientSendHandle(send.get("invocationId", ""), 200)  # TODO: verify

    async def workflow_call(
        self,
        tpe: HandlerType[I, O],
        key: str,
        arg: I,
        idempotency_key: str | None = None,
        headers: typing.Dict[str, str] | None = None,
    ) -> O:
        return await self.object_call(tpe, key, arg, idempotency_key=idempotency_key, headers=headers)

    async def workflow_send(
        self,
        tpe: HandlerType[I, O],
        key: str,
        arg: I,
        send_delay: typing.Optional[timedelta] = None,
        idempotency_key: str | None = None,
        headers: typing.Dict[str, str] | None = None,
    ) -> RestateClientSendHandle:
        return await self.object_send(
            tpe,
            key,
            arg,
            send_delay=send_delay,
            idempotency_key=idempotency_key,
            headers=headers,
        )

    async def generic_call(
        self,
        service: str,
        handler: str,
        arg: bytes,
        key: str | None = None,
        idempotency_key: str | None = None,
        headers: typing.Dict[str, str] | None = None,
        scope: str | None = None,
        limit_key: str | None = None,
    ) -> bytes:
        serde = BytesSerde()
        call_handle = await self.do_raw_call(
            service=service,
            handler=handler,
            input_param=arg,
            input_serde=serde,
            output_serde=serde,
            key=key,
            idempotency_key=idempotency_key,
            headers=headers,
            scope=scope,
            limit_key=limit_key,
        )
        return call_handle

    async def generic_send(
        self,
        service: str,
        handler: str,
        arg: bytes,
        key: str | None = None,
        send_delay: timedelta | None = None,
        idempotency_key: str | None = None,
        headers: typing.Dict[str, str] | None = None,
        scope: str | None = None,
        limit_key: str | None = None,
    ) -> RestateClientSendHandle:
        serde = BytesSerde()
        output_serde: Serde[dict] = JsonSerde()

        send_handle_json = await self.do_raw_call(
            service=service,
            handler=handler,
            input_param=arg,
            input_serde=serde,
            output_serde=output_serde,
            key=key,
            send_delay=send_delay,
            send=True,
            idempotency_key=idempotency_key,
            headers=headers,
            scope=scope,
            limit_key=limit_key,
        )

        return RestateClientSendHandle(send_handle_json.get("invocationId", ""), 200)  # TODO: verify


class ScopedClient(RestateScopedClient):
    """
    A scoped client returned by ``client.scope(scope_key)``.

    Re-dispatches to the underlying :class:`Client` with the captured scope and a
    per-call ``limit_key``.
    """

    def __init__(self, client: Client, scope_key: str):
        self.client = client
        self.scope_key = scope_key

    async def service_call(
        self,
        tpe: HandlerType[I, O],
        arg: I,
        limit_key: str | None = None,
        idempotency_key: str | None = None,
        headers: typing.Dict[str, str] | None = None,
    ) -> O:
        return await self.client.do_call(
            tpe,
            arg,
            idempotency_key=idempotency_key,
            headers=headers,
            scope=self.scope_key,
            limit_key=limit_key,
        )

    async def service_send(
        self,
        tpe: HandlerType[I, O],
        arg: I,
        send_delay: typing.Optional[timedelta] = None,
        limit_key: str | None = None,
        idempotency_key: str | None = None,
        headers: typing.Dict[str, str] | None = None,
    ) -> RestateClientSendHandle:
        send_handle = await self.client.do_call(
            tpe,
            parameter=arg,
            send=True,
            send_delay=send_delay,
            idempotency_key=idempotency_key,
            headers=headers,
            force_json_output=True,
            scope=self.scope_key,
            limit_key=limit_key,
        )
        send = typing.cast(typing.Dict[str, str], send_handle)
        return RestateClientSendHandle(send.get("invocationId", ""), 200)

    async def object_call(
        self,
        tpe: HandlerType[I, O],
        key: str,
        arg: I,
        limit_key: str | None = None,
        idempotency_key: str | None = None,
        headers: typing.Dict[str, str] | None = None,
    ) -> O:
        return await self.client.do_call(
            tpe,
            arg,
            key,
            idempotency_key=idempotency_key,
            headers=headers,
            scope=self.scope_key,
            limit_key=limit_key,
        )

    async def object_send(
        self,
        tpe: HandlerType[I, O],
        key: str,
        arg: I,
        send_delay: typing.Optional[timedelta] = None,
        limit_key: str | None = None,
        idempotency_key: str | None = None,
        headers: typing.Dict[str, str] | None = None,
    ) -> RestateClientSendHandle:
        send_handle = await self.client.do_call(
            tpe,
            parameter=arg,
            key=key,
            send=True,
            send_delay=send_delay,
            idempotency_key=idempotency_key,
            headers=headers,
            force_json_output=True,
            scope=self.scope_key,
            limit_key=limit_key,
        )
        send = typing.cast(typing.Dict[str, str], send_handle)
        return RestateClientSendHandle(send.get("invocationId", ""), 200)

    async def workflow_call(
        self,
        tpe: HandlerType[I, O],
        key: str,
        arg: I,
        limit_key: str | None = None,
        idempotency_key: str | None = None,
        headers: typing.Dict[str, str] | None = None,
    ) -> O:
        return await self.client.do_call(
            tpe,
            arg,
            key,
            idempotency_key=idempotency_key,
            headers=headers,
            scope=self.scope_key,
            limit_key=limit_key,
        )

    async def workflow_send(
        self,
        tpe: HandlerType[I, O],
        key: str,
        arg: I,
        send_delay: typing.Optional[timedelta] = None,
        limit_key: str | None = None,
        idempotency_key: str | None = None,
        headers: typing.Dict[str, str] | None = None,
    ) -> RestateClientSendHandle:
        send_handle = await self.client.do_call(
            tpe,
            parameter=arg,
            key=key,
            send=True,
            send_delay=send_delay,
            idempotency_key=idempotency_key,
            headers=headers,
            force_json_output=True,
            scope=self.scope_key,
            limit_key=limit_key,
        )
        send = typing.cast(typing.Dict[str, str], send_handle)
        return RestateClientSendHandle(send.get("invocationId", ""), 200)


def resolve_ingress(
    ingress: typing.Optional[str], headers: typing.Optional[typing.Dict[str, str]]
) -> typing.Tuple[str, typing.Optional[typing.Dict[str, str]]]:
    """
    The ingress URL and default headers: the given ones, or the URL and bearer token of
    ``RESTATE_INGRESS_KEY`` (an ingress key from the Cloud UI, Development → Configure Client).
    """
    if ingress:
        return ingress, headers
    # pylint: disable=import-error,no-name-in-module,import-outside-toplevel
    from restate._internal import INGRESS_KEY_URL, ConnectError, IngressKey

    key = IngressKey.from_env()
    if key is None:
        raise ConnectError(
            "create_client(): ingress is required — pass the ingress URL, or set RESTATE_INGRESS_KEY "
            f"with an ingress key from {INGRESS_KEY_URL}"
        )
    merged = dict(headers or {})
    if not any(name.lower() == "authorization" for name in merged):
        merged["Authorization"] = key.bearer()
    return key.ingress_url(), merged


@asynccontextmanager
async def create_client(
    ingress: typing.Optional[str] = None,
    headers: typing.Optional[typing.Dict[str, str]] = None,
    journal_value_codec: typing.Optional[JournalValueCodec] = None,
) -> typing.AsyncGenerator[RestateClient, None]:
    """
    Create a new Restate client.

    Args:
        ingress: The base URL of the Restate ingress. When omitted, the URL and the bearer
            token come from ``RESTATE_INGRESS_KEY``, an ingress key from the Cloud UI
            (Development → Configure Client).
        headers: Optional default headers to send with every request.
        journal_value_codec: Optional journal value codec. When set, request bodies are encoded and
            call responses decoded through it. It must match the codec configured on the endpoint.
            NOTE: This is experimental and may change in future releases.
    """
    ingress, headers = resolve_ingress(ingress, headers)
    async with httpx2.AsyncClient(base_url=ingress, headers=headers, http2=True, timeout=TIMEOUT) as http_client:
        yield Client(http_client, headers, journal_codec=journal_value_codec)
