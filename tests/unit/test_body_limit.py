"""The body limit counts bytes as they arrive, whatever the headers claim."""

import asyncio
from collections.abc import MutableMapping
from typing import Any

import pytest

from veriledger.api.problems import BodyLimit

Message = MutableMapping[str, Any]


def run(chunks: list[bytes], limit: int = 10) -> tuple[list[bytes], list[Message]]:
    """Send `chunks` through the limit. Returns what the app read, and the responses."""
    incoming: list[Message] = [
        {"type": "http.request", "body": chunk, "more_body": n < len(chunks) - 1}
        for n, chunk in enumerate(chunks)
    ]
    read: list[bytes] = []
    sent: list[Message] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        message = await receive()
        read.append(message["body"])
        assert message["more_body"] is False

    async def receive() -> Message:
        return incoming.pop(0)

    async def send(message: Message) -> None:
        sent.append(message)

    scope = {"type": "http", "method": "POST", "path": "/", "headers": []}
    asyncio.run(BodyLimit(app, limit=limit)(scope, receive, send))
    return read, sent


@pytest.mark.parametrize("chunks", [[b""], [b"0123456789"], [b"01234", b"56789"]])
def test_a_body_within_the_limit_reaches_the_app_whole(chunks: list[bytes]) -> None:
    read, sent = run(chunks)
    assert (read, sent) == ([b"".join(chunks)], [])


@pytest.mark.parametrize(
    "chunks", [[b"0123456789X"], [b"01234", b"56789", b"X"], [b"X"] * 11], ids=len
)
def test_a_body_over_the_limit_never_reaches_the_app(chunks: list[bytes]) -> None:
    read, sent = run(chunks)
    assert read == []
    assert sent[0]["status"] == 413
