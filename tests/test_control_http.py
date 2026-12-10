"""Exercise the product HTTPS owner against real TLS and connection failures."""
import asyncio
import base64
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
import zipfile

from aiohttp import web
from aiohttp.test_utils import TestServer
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'web'))
from tunnel.onboarding import setup_tls


class ControlHttpsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix='bugg-control-https-')
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        context, _ = setup_tls(self.root)
        self.calls, self.connections, self.tasks, self.writers = [], 0, set(), set()
        self.drop_first = self.drop_response = False
        self.delay_handshake = 0
        self.delivery_failure = None
        self.social_calls = []

        async def respond(request):
            body = await request.json()
            self.calls.append((request.transport, request.headers.get('Authorization'), body))
            if self.drop_response:
                request.transport.abort()
            return web.json_response(body)

        async def feedback(request):
            body = await request.json()
            self.calls.append((request.transport, request.headers.get('Authorization'), body))
            return web.json_response({'accepted': True, 'id': body['id'], 'sha256': body['sha256']})

        async def social(request):
            body = await request.json()
            path = request.path.removeprefix('/v1/')
            self.social_calls.append((path, body))
            if path == self.delivery_failure:
                self.delivery_failure = None
                return web.json_response({'error': {'code': 'unavailable'}}, status=503)
            responses = {
                'health': {'signing_public_key': 'test'},
                'identity/challenge': {'challenge_id': 'challenge', 'message': 'signed challenge'},
                'identity/prove': {'id': 'account', 'token': 'control-token', 'expires_at': int(time.time()) + 3600},
                'presence/open': {'session_id': 'session'},
                'social/apply': {'ok': True},
                'social/inbox': {'events': [{'cursor': 7}], 'cursor': 7},
                'social/ack': {'ok': True},
                'social/state': {'friends': ['friend']},
            }
            return web.json_response(responses[path])

        app = web.Application()
        app.router.add_post('/v1/probe', respond)
        app.router.add_post('/v1/feedback/submit', feedback)
        app.router.add_post('/v1/{operation:.*}', social)
        self.server = TestServer(app)
        await self.server.start_server(ssl=context)
        self.addAsyncCleanup(self.server.close)

        async def accepted(reader, writer):
            task = asyncio.current_task()
            self.tasks.add(task)
            self.writers.add(writer)
            self.connections += 1
            upstream = None
            try:
                if self.drop_first and self.connections == 1:
                    await reader.read(1)
                    writer.transport.abort()
                    return
                if self.delay_handshake:
                    await asyncio.sleep(self.delay_handshake)
                remote, upstream = await asyncio.open_connection('127.0.0.1', self.server.port)
                self.writers.add(upstream)

                async def copy(source, target):
                    while block := await source.read(65536):
                        target.write(block)
                        await target.drain()
                    target.close()

                await asyncio.gather(copy(reader, upstream), copy(remote, writer))
            except (ConnectionError, asyncio.CancelledError):
                pass
            finally:
                for stream in (writer, upstream):
                    if stream:
                        stream.close()
                        self.writers.discard(stream)
                self.tasks.discard(task)

        self.proxy = await asyncio.start_server(accepted, '127.0.0.1', 0)
        self.addAsyncCleanup(self.close_proxy)
        self.origin = 'https://127.0.0.1:' + str(self.proxy.sockets[0].getsockname()[1])

    async def close_proxy(self):
        self.proxy.close()
        await self.proxy.wait_closed()
        for writer in tuple(self.writers):
            writer.close()
        for task in tuple(self.tasks):
            task.cancel()
        await asyncio.gather(*tuple(self.tasks), return_exceptions=True)

    async def probe(self, ca=None, profile=None):
        binary = os.environ['BUGGCRAFT_HTTP_PROBE']
        process = await asyncio.create_subprocess_exec(
            binary, self.origin, str(ca or self.root / 'cert.pem'),
            *([str(profile)] if profile else []),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        self.addAsyncCleanup(self.stop_process, process)
        output, errors = await asyncio.wait_for(process.communicate(), 20)
        self.assertEqual(output, b'')
        return process.returncode, errors.decode(errors='replace')

    async def check_delivery_retry(self, failure):
        def encoded(value):
            return base64.urlsafe_b64encode(value).decode().rstrip('=')

        key = ec.generate_private_key(ec.SECP256R1()).private_numbers()
        public = {name: encoded(getattr(key.public_numbers, name).to_bytes(32, 'big'))
                  for name in ('x', 'y')}
        claims = {'a': 'account', 'e': int(time.time()) + 3600, 's': 'signature',
                  'g': {'d': public, 'r': 'device'}}
        token = 'acct1.' + encoded(json.dumps(claims).encode()) + '.test~' + encoded(key.private_value.to_bytes(32, 'big'))
        profile = self.root / 'identity.json'
        pinned = ed25519.Ed25519PrivateKey.generate().public_key().public_bytes(
            serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).decode()
        profile.write_text(json.dumps({
            'server_host': '127.0.0.1', 'server_port': 22, 'token': token, 'server_public_key': pinned,
            'control': {'protocol': 1, 'origin': self.origin, 'signing_public_key': 'test',
                        'certificate': {}, 'issuer_signature': 'test',
                        'ca_pem': (self.root / 'cert.pem').read_text()},
        }))
        self.delivery_failure = failure
        self.assertEqual(await self.probe(profile=profile), (0, ''))
        self.assertEqual(sum(path == 'social/apply' for path, _ in self.social_calls), 1)
        self.assertEqual([body['after'] for path, body in self.social_calls if path == 'social/inbox'], [0, 0, 7])
        self.assertEqual(sum(path == 'social/state' for path, _ in self.social_calls), 3)

    async def test_inbox_failure_preserves_committed_operation_and_retries_cursor(self):
        await self.check_delivery_retry('social/inbox')

    async def test_feedback_submits_before_node_login(self):
        archive = self.root / 'feedback.zip'
        with zipfile.ZipFile(archive, 'w') as fixture:
            fixture.writestr('diagnostics.log', b'x' * (100 * 1024))
        data = archive.read_bytes()
        checksum = hashlib.sha256(data).hexdigest()
        params = {'origin': self.origin, 'ca_pem': (self.root / 'cert.pem').read_text(),
                  'archive': str(archive), 'metadata': {'id': 'anonymous-test', 'message': 'Problem',
                                                       'expected': 'Expected', 'contact': ''}}
        process = await asyncio.create_subprocess_exec(
            os.environ['BUGGCRAFT_FEEDBACK_BRIDGE'], '--native-bridge',
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
        self.addAsyncCleanup(self.stop_process, process)
        for request_id, consent in enumerate((False, True), 1):
            request = {'jsonrpc': '2.0', 'id': request_id, 'method': 'feedback.submit',
                       'params': dict(params, consent=consent)}
            process.stdin.write(json.dumps(request).encode() + b'\n')
            await process.stdin.drain()
            response = json.loads(await asyncio.wait_for(process.stdout.readline(), 15))
            self.assertEqual(response['id'], request_id)
            if not consent:
                self.assertIn('consent', response['error']['message'])
                self.assertEqual(self.calls, [])
            else:
                self.assertEqual(response['result'],
                                 {'accepted': True, 'id': 'anonymous-test', 'sha256': checksum})
        self.assertEqual(len(self.calls), 1)
        _, authorization, submitted = self.calls[0]
        self.assertIsNone(authorization)
        self.assertEqual(base64.b64decode(submitted['archive']), data)
        self.assertEqual(submitted['sha256'], checksum)

    async def test_ack_failure_preserves_committed_operation_and_retries_cursor(self):
        await self.check_delivery_retry('social/ack')

    async def stop_process(self, process):
        if process.returncode is None:
            process.kill()
            await process.wait()

    async def test_reuses_tls_connection_and_clears_previous_authorization(self):
        self.assertEqual(await self.probe(), (0, ''))
        self.assertEqual(self.connections, 1)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual([call[1] for call in self.calls], ['Bearer test-token', None])

    async def test_retries_handshake_reset_without_duplicate_http_operation(self):
        self.drop_first = True
        self.assertEqual(await self.probe(), (0, ''))
        self.assertEqual(self.connections, 2)
        self.assertEqual([call[2]['sequence'] for call in self.calls], [0, 1])

    async def test_tls_handshake_can_use_the_remaining_request_deadline(self):
        self.delay_handshake = 7.5
        self.assertEqual(await self.probe(), (0, ''))
        self.assertEqual(self.connections, 1)
        self.assertEqual(len(self.calls), 2)

    async def test_does_not_replay_post_after_server_reads_body(self):
        self.drop_response = True
        status, error = await self.probe()
        self.assertEqual(status, 1)
        self.assertIn('curl=', error)
        self.assertIn('phase=response', error)
        self.assertEqual(len(self.calls), 1)

    async def test_does_not_retry_untrusted_certificate(self):
        other = self.root / 'untrusted'
        other.mkdir()
        setup_tls(other)
        status, error = await self.probe(other / 'cert.pem')
        self.assertEqual(status, 1)
        self.assertIn('curl=60', error)
        self.assertEqual(self.connections, 1)
        self.assertEqual(self.calls, [])
