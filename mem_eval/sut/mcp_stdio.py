"""Attach one MCP stdio session to the task-owned resident service.

The worker launches this file as its stdio command. The private loopback hop lets
independent build and query processes share the same native memory kernel.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import socket
import sys
import threading
from collections.abc import AsyncIterator
from contextlib import suppress
from typing import Any


class _TextWriter:
    def __init__(self, writer: asyncio.StreamWriter) -> None:
        self.writer = writer

    async def write(self, text: str) -> None:
        self.writer.write(text.encode())

    async def flush(self) -> None:
        await self.writer.drain()


async def _lines(reader: asyncio.StreamReader) -> AsyncIterator[str]:
    async for line in reader:
        yield line.decode()


async def serve(native: Any, listener: socket.socket, owner_fd: int, token: str) -> None:
    """Serve authenticated loopback stdio-over-socket MCP sessions until ``owner_fd`` closes."""
    from mcp.server.stdio import stdio_server

    async def session(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            hello = await asyncio.wait_for(reader.readexactly(len(token) + 1), timeout=5)
            if not secrets.compare_digest(hello, token.encode() + b"\n"):
                return
            async with stdio_server(stdin=_lines(reader), stdout=_TextWriter(writer)) as (
                read,
                write,
            ):
                # pylint: disable=protected-access
                protocol = native.mcp._mcp_server
                await protocol.run(read, write, protocol.create_initialization_options())
        except (asyncio.IncompleteReadError, ConnectionError, TimeoutError):
            return
        finally:
            writer.close()

    loop = asyncio.get_running_loop()
    stopped = asyncio.Event()
    loop.add_reader(owner_fd, stopped.set)
    try:
        async with (
            # pylint: disable=protected-access
            native._lifespan(native.mcp),
            await asyncio.start_server(session, sock=listener, limit=32 << 20),
        ):
            await stopped.wait()
    finally:
        loop.remove_reader(owner_fd)


def relay() -> None:
    """Relay process stdin/stdout over the task-owned loopback MCP stdio socket."""
    with socket.create_connection(("127.0.0.1", int(os.environ["MINI8_STDIO_PORT"]))) as peer:
        peer.sendall(os.environ["MINI8_STDIO_SECRET"].encode() + b"\n")

        def send() -> None:
            with suppress(OSError):
                while True:
                    block = getattr(sys.stdin.buffer, "read1", sys.stdin.buffer.read)(65536)
                    if not block:
                        break
                    peer.sendall(block)
                peer.shutdown(socket.SHUT_WR)

        threading.Thread(target=send, daemon=True).start()
        while True:
            block = peer.recv(65536)
            if not block:
                break
            sys.stdout.buffer.write(block)
            sys.stdout.buffer.flush()


__all__ = ["relay", "serve"]

if __name__ == "__main__":
    relay()
