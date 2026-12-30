"""Classify only explicit provider rejections. Never record provider error bodies."""

import msgspec
from aiohttp import ClientResponse


class _Error(msgspec.Struct):
    code: str | None = None
    type: str | None = None
    message: str = ""


class _Envelope(msgspec.Struct):
    error: _Error


async def rejected_for_context(response: ClientResponse) -> bool:
    if response.status not in (400, 413, 422):
        return False
    data = bytearray()
    async for chunk in response.content.iter_chunked(8192):
        data.extend(chunk)
        if len(data) > 32768:
            return False
    try:
        error = msgspec.json.decode(data, type=_Envelope).error
    except msgspec.DecodeError, RecursionError:
        return False
    return error.code in ("context_length_exceeded", "context_window_exceeded") or (
        error.type in ("invalid_request_error", "context_length_exceeded")
        and any(
            phrase in error.message.lower()
            for phrase in (
                "prompt is too long",
                "maximum context length",
                "exceeds the context window",
                "input exceeds the context window",
                "too many input tokens",
            )
        )
    )
