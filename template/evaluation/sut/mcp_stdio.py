"""Attach one MCP stdio session to the task-owned resident service.

The worker launches this file as its stdio command. The private loopback hop lets
independent build and query processes share the same native memory kernel.
"""
import asyncio
import os
import secrets
import socket
import sys
import threading


class _TextWriter:
    def __init__(self, writer):
        self.writer = writer

    async def write(self, text):
        self.writer.write(text.encode())

    async def flush(self):
        await self.writer.drain()


async def _lines(reader):
    async for line in reader:
        yield line.decode()


async def serve(native, listener, owner_fd, token):
    from mcp.server.stdio import stdio_server

    async def session(reader, writer):
        try:
            hello = await asyncio.wait_for(reader.readexactly(len(token) + 1), timeout=5)
            if not secrets.compare_digest(hello, token.encode() + b"\n"):
                return
            async with stdio_server(stdin=_lines(reader), stdout=_TextWriter(writer)) as (read, write):
                protocol = native.mcp._mcp_server
                await protocol.run(read, write, protocol.create_initialization_options())
        except (asyncio.IncompleteReadError, ConnectionError, TimeoutError):
            pass
        finally:
            writer.close()

    loop = asyncio.get_running_loop()
    stopped = asyncio.Event()
    loop.add_reader(owner_fd, stopped.set)
    try:
        async with native._lifespan(native.mcp), await asyncio.start_server(session, sock=listener, limit=32 << 20):
            await stopped.wait()
    finally:
        loop.remove_reader(owner_fd)


def relay():
    with socket.create_connection(("127.0.0.1", int(os.environ["MINI8_STDIO_PORT"]))) as peer:
        peer.sendall(os.environ["MINI8_STDIO_SECRET"].encode() + b"\n")

        def send():
            try:
                while block := sys.stdin.buffer.read1(65536):
                    peer.sendall(block)
                peer.shutdown(socket.SHUT_WR)
            except OSError:
                pass

        threading.Thread(target=send, daemon=True).start()
        while block := peer.recv(65536):
            sys.stdout.buffer.write(block)
            sys.stdout.buffer.flush()


if __name__ == "__main__":
    relay()
