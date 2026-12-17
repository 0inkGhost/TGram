import asyncio
import json

_EVENTS = frozenset({"turn/completed", "item/completed"})
_MAX_FRAME = 2**20


class CodexWire:
    def __init__(self, output, input_stream):
        self.output = output
        self.input = input_stream
        self.counter = 0
        self.waiting = {}
        self.events = asyncio.Queue(maxsize=256)
        self.closed = asyncio.Event()
        self.reader = asyncio.create_task(self._read())

    async def initialize(self):
        await self.request("initialize", {
            "clientInfo": {"name": "tgmcp", "title": "Telegram MCP", "version": "0.1.0"},
            "capabilities": {"experimentalApi": True},
        })
        await self._send({"method": "initialized"})

    async def request(self, method, params, *, timeout=15):
        if self.closed.is_set():
            raise RuntimeError("CODEX_RPC_CLOSED")
        self.counter += 1
        request_id = self.counter
        pending = self.waiting[request_id] = asyncio.get_running_loop().create_future()
        try:
            async with asyncio.timeout(timeout):
                await self._send({"id": request_id, "method": method, "params": params})
                return await pending
        finally:
            self.waiting.pop(request_id, None)
            if not pending.done():
                pending.cancel()

    async def next_event(self):
        if not self.events.empty():
            return self.events.get_nowait()
        reading = asyncio.create_task(self.events.get())
        closed = asyncio.create_task(self.closed.wait())
        try:
            await asyncio.wait({reading, closed}, return_when=asyncio.FIRST_COMPLETED)
            if reading.done():
                return reading.result()
            raise RuntimeError("CODEX_RPC_CLOSED")
        finally:
            for task in (reading, closed):
                task.cancel()
            await asyncio.gather(reading, closed, return_exceptions=True)

    async def close(self):
        self.reader.cancel()
        await asyncio.gather(self.reader, return_exceptions=True)
        self.closed.set()

    async def _send(self, packet):
        try:
            data = (json.dumps(packet, ensure_ascii=True, separators=(",", ":")) + "\n").encode("ascii")
            if len(data) > _MAX_FRAME:
                raise ValueError
            self.input.write(data)
            await self.input.drain()
        except (OSError, ValueError):
            raise RuntimeError("CODEX_RPC_WRITE_FAILED") from None

    async def _read(self):
        try:
            while line := await self.output.readline():
                packet = json.loads(line)
                if not isinstance(packet, dict):
                    break
                if "method" in packet:
                    await self._notification(packet)
                elif type(packet.get("id")) is int:
                    pending = self.waiting.get(packet["id"])
                    if pending is not None and not pending.done():
                        if isinstance(packet.get("result"), dict) and "error" not in packet:
                            pending.set_result(packet["result"])
                        else:
                            pending.set_exception(RuntimeError("CODEX_RPC_REJECTED"))
        except (OSError, ValueError, RuntimeError, asyncio.QueueFull):
            pass
        finally:
            self.closed.set()
            for pending in self.waiting.values():
                if not pending.done():
                    pending.set_exception(RuntimeError("CODEX_RPC_CLOSED"))

    async def _notification(self, packet):
        if "id" in packet:
            # An approval request cannot be satisfied by a Telegram command.
            if type(packet["id"]) in (str, int):
                await self._send({"id": packet["id"], "error": {"code": -32601, "message": "Request denied"}})
        elif packet["method"] in _EVENTS and isinstance(packet.get("params"), dict):
            self.events.put_nowait(packet)
