"""A relay in front of an SSH server that can fall silent: the same on every system.

Silent means what a network without a way is: nothing is passed on and nothing is
closed, so neither side hears that the other one is unreachable. What was open
then stays dead; only connections made after :meth:`speak` get through again.
"""
import asyncio


class Relay:
    def __init__(self, port: int) -> None:
        self._to = port
        self._silent = False
        self._pumps: set[asyncio.Task] = set()
        self._writers: list[asyncio.StreamWriter] = []

    async def __aenter__(self) -> "Relay":
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_) -> None:
        self.silence()
        self._server.close()
        for writer in self._writers:
            writer.transport.abort()

    def silence(self) -> None:
        self._silent = True
        for pump in self._pumps:
            pump.cancel()

    def speak(self) -> None:
        self._silent = False

    async def _accept(self, reader, writer) -> None:
        self._writers.append(writer)
        if self._silent:
            return
        to_reader, to_writer = await asyncio.open_connection("127.0.0.1", self._to)
        self._writers.append(to_writer)
        for pump in (self._pump(reader, to_writer), self._pump(to_reader, writer)):
            task = asyncio.create_task(pump)
            self._pumps.add(task)
            task.add_done_callback(self._pumps.discard)

    async def _pump(self, reader, writer) -> None:
        try:
            while data := await reader.read(64 * 1024):
                writer.write(data)
                await writer.drain()
        except OSError:
            pass
        writer.close()  # not reached when silenced
