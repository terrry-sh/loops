"""Common response headers for local browser clients."""

from aiohttp import web


def protect_response(
    response: web.StreamResponse, *, policy: str
) -> web.StreamResponse:
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = policy
    return response
