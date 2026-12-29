"""Exercise the Android observer's WebSocket upgrade on loopback."""

import asyncio
from pathlib import Path
import tempfile
import unittest

from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import InvalidStatus

from android_service_checks import ObservedLink
from common import SUBPROTOCOL


class AndroidLinkTest(unittest.IsolatedAsyncioTestCase):
    async def test_phone_opens_only_after_upstream_accepts(self):
        arrived, release, opened = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def hold(_conn, _request):
            arrived.set()
            await asyncio.wait_for(release.wait(), 5)

        async def reply(ws):
            await ws.send(await ws.recv())
            await ws.wait_closed()

        async def phone(url):
            async with connect(url, subprotocols=[SUBPROTOCOL], proxy=None) as ws:
                opened.set()
                await ws.send('{"type":"ping"}')
                self.assertEqual(await ws.recv(), '{"type":"ping"}')

        async with serve(reply, "127.0.0.1", 0, process_request=hold, subprotocols=[SUBPROTOCOL]) as server:
            url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            with tempfile.TemporaryDirectory() as directory:
                link = ObservedLink(Path(directory), url, "normal")
                try:
                    async with serve(link.handle, "127.0.0.1", 0, process_request=link.accept_handshake,
                                     subprotocols=[SUBPROTOCOL]) as proxy:
                        address = f"ws://127.0.0.1:{proxy.sockets[0].getsockname()[1]}"
                        task = asyncio.create_task(phone(address))
                        try:
                            await asyncio.wait_for(arrived.wait(), 3)
                            with self.assertRaises(asyncio.TimeoutError):
                                await asyncio.wait_for(opened.wait(), 0.25)
                        finally:
                            release.set()
                            await asyncio.wait_for(task, 4)
                        server.close()
                        await server.wait_closed()
                        with self.assertRaises(InvalidStatus) as error:
                            async with connect(address, subprotocols=[SUBPROTOCOL], proxy=None):
                                self.fail("Downstream upgrade succeeded with the upstream closed")
                        self.assertEqual(error.exception.response.status_code, 502)
                finally:
                    await link.close()


if __name__ == "__main__":
    unittest.main()
