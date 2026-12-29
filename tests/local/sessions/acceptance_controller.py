"""JSON line transport for Android test instrumentation."""

import asyncio
import hashlib
import json
import re
import time

RPC_LIMIT = 8 * 1024 * 1024
PCM_PART_BYTES = 8 * 1024


class JsonPeer:
    def __init__(self, job, reader, writer):
        self.job, self.reader, self.writer = job, reader, writer
        self.sequence = 0
        self.failure = None
        self.lock = asyncio.Lock()

    async def receive_pcm_parts(self, header):
        size = header['pcmTransfer']
        if (type(size) is not int or not PCM_PART_BYTES < size <= RPC_LIMIT
                or not isinstance(header.get('sha256'), str) or not re.fullmatch('[0-9a-f]{64}', header['sha256'])):
            raise ValueError('Invalid native PCM transfer declaration')
        original = bytearray()
        while len(original) < size:
            ack = dict(job=self.job, sequence=self.sequence, pcmOffset=len(original))
            self.writer.write((json.dumps(ack, separators=(',', ':')) + '\n').encode())
            await self.writer.drain()
            original.extend(await self.reader.readexactly(min(PCM_PART_BYTES, size-len(original))))
        if hashlib.sha256(original).hexdigest() != header['sha256']:
            raise ValueError('Native PCM response digest differs')
        return json.loads(original)

    async def command(self, command, *, preserve_clock_bounds=False, **args):
        async with self.lock:
            if self.failure is not None:
                raise ValueError('Previous controller RPC failed: ' + self.failure)
            try:
                request = dict(args, job=self.job, sequence=self.sequence, command=command)
                wire = (json.dumps(request, separators=(',', ':')) + '\n').encode()
                if preserve_clock_bounds:
                    host_sent = time.monotonic_ns()
                self.writer.write(wire)
                del wire
                await self.writer.drain()
                if preserve_clock_bounds:
                    async def read_clock_response():
                        line = await self.reader.readline()
                        return line, time.monotonic_ns()
                    line, host_received = await asyncio.wait_for(read_clock_response(), 20)
                else:
                    line = await asyncio.wait_for(self.reader.readline(), 20)
                if not line or len(line) > RPC_LIMIT:
                    raise ValueError('Missing or oversized controller response: '
                                     + f'command={command[:80]} sequence={self.sequence} bytes={len(line)}')
                response = json.loads(line)
                if 'pcmTransfer' in response:
                    if (command != 'pcm' or response.get('job') != self.job
                            or response.get('sequence') != self.sequence):
                        raise ValueError('Unexpected native PCM transfer')
                    response = await asyncio.wait_for(self.receive_pcm_parts(response), 20)
                if response.get('job') != self.job or response.get('sequence') != self.sequence:
                    raise ValueError('Controller identity/sequence differs')
                payload = response['payload']
                if preserve_clock_bounds:
                    if (command != 'clock' or not isinstance(payload, dict)
                            or any(type(value) is not int or value < 0 for value in (
                                payload.get('nanoTime'), payload.get('elapsedNs'),
                                response.get('enteredNs'), response.get('leavingNs')))
                            or response['enteredNs'] != payload['nanoTime']
                            or response['leavingNs'] < response['enteredNs']):
                        raise ValueError('Native clock response bounds differ')
                    # Bound the actual write/read inside host adapter processing.
                    # Native elapsedNs is BOOTTIME; entry/exit remain MONOTONIC.
                    payload = dict(payload, leavingNs=response['leavingNs'],
                                   hostSentNs=host_sent, hostReceivedNs=host_received)
                self.sequence += 1
                return payload
            except BaseException as error:
                # A lost reply leaves sequence consumption unknown; never send another request.
                self.failure = type(error).__name__ + ': ' + str(error)[:512]
                raise
