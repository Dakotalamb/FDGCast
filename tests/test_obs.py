import asyncio
import unittest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
from forgecast.obs import ObsClient, auth_response


class ObsTests(unittest.IsolatedAsyncioTestCase):
    async def test_handshake_request_event_and_failure(self):
        async def fake_obs(request):
            ws=web.WebSocketResponse()
            await ws.prepare(request)
            await ws.send_json({'op':0,'d':{'rpcVersion':1,'authentication':{'salt':'salt','challenge':'challenge'}}})
            identify=await ws.receive_json()
            self.assertEqual(identify['d']['authentication'],auth_response('password','salt','challenge'))
            await ws.send_json({'op':2,'d':{'negotiatedRpcVersion':1}})
            await ws.send_json({'op':5,'d':{'eventType':'CurrentProgramSceneChanged','eventData':{'sceneName':'Test'}}})
            async for msg in ws:
                d=msg.json()['d']
                await ws.send_json({'op':7,'d':{'requestId':d['requestId'],'requestStatus':{'result':d['requestType']=='GetStats','code':100},'responseData':{'activeFps':60}}})
            return ws
        app=web.Application()
        app.router.add_get('/',fake_obs)
        server=TestServer(app)
        await server.start_server()
        try:
            async with ClientSession() as session:
                events=[]
                client=ObsClient(session,events.append)
                await client.connect(server.port,'password')
                result=await client.request('GetStats')
                self.assertEqual(result['activeFps'],60)
                self.assertEqual(events[0]['eventData']['sceneName'],'Test')
                with self.assertRaises(RuntimeError):await client.request('Unknown')
                await client.close()
                self.assertFalse(client.connected)
                with self.assertRaises(ConnectionError):await client.request('GetStats')
        finally:
            await server.close()


class ObsRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def start_obs(self, handler):
        app = web.Application()
        app.router.add_get('/', handler)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        session = ClientSession()
        self.addAsyncCleanup(session.close)
        return server, session

    async def test_stream_event_handler_failure_does_not_disconnect(self):
        async def fake_obs(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.send_json({'op': 0, 'd': {'rpcVersion': 1}})
            identify = await ws.receive_json()
            self.assertEqual(identify['d']['eventSubscriptions'], 68)
            await ws.send_json({'op': 2, 'd': {}})
            await ws.send_json({'op': 5, 'd': {'eventType': 'StreamStateChanged'}})
            async for message in ws:
                d = message.json()['d']
                await ws.send_json({'op': 7, 'd': {'requestId': d['requestId'],
                    'requestStatus': {'result': True}, 'responseData': {'outputActive': True}}})
            return ws
        server, session = await self.start_obs(fake_obs)
        def broken_handler(event):
            raise KeyError('new event shape')
        client = ObsClient(session, broken_handler)
        self.addAsyncCleanup(client.close)
        await client.connect(server.port, '')
        with self.assertLogs('forgecast.obs', level='WARNING'):
            self.assertTrue((await client.request('GetStreamStatus'))['outputActive'])
        self.assertTrue(client.connected)
        self.assertEqual(client.last_error, '')

    async def test_server_close_fails_pending_request_and_can_reconnect(self):
        connections = 0
        async def fake_obs(request):
            nonlocal connections
            connections += 1
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.send_json({'op': 0, 'd': {'rpcVersion': 1}})
            await ws.receive_json()
            await ws.send_json({'op': 2, 'd': {}})
            async for message in ws:
                if connections == 1:
                    await ws.close(code=4009, message=b'Not identified')
                    break
                d = message.json()['d']
                await ws.send_json({'op': 7, 'd': {'requestId': d['requestId'],
                    'requestStatus': {'result': True}, 'responseData': {'activeFps': 60}}})
            return ws
        server, session = await self.start_obs(fake_obs)
        client = ObsClient(session, lambda event: None)
        self.addAsyncCleanup(client.close)
        await client.connect(server.port, '')
        with self.assertRaises(ConnectionError):
            await client.request('GetStats')
        self.assertFalse(client.connected)
        self.assertIn('4009', client.last_error)
        self.assertFalse(client.pending)
        await client.connect(server.port, '')
        self.assertEqual((await client.request('GetStats'))['activeFps'], 60)
        self.assertEqual(client.last_error, '')

    async def test_simultaneous_pairing_keeps_one_live_reader(self):
        async def fake_obs(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.send_json({'op': 0, 'd': {'rpcVersion': 1}})
            await ws.receive_json()
            await asyncio.sleep(.01)
            await ws.send_json({'op': 2, 'd': {}})
            async for message in ws:
                d = message.json()['d']
                await ws.send_json({'op': 7, 'd': {'requestId': d['requestId'],
                    'requestStatus': {'result': True}, 'responseData': {}}})
            return ws
        server, session = await self.start_obs(fake_obs)
        client = ObsClient(session, lambda event: None)
        self.addAsyncCleanup(client.close)
        await asyncio.gather(client.connect(server.port, ''), client.connect(server.port, ''))
        await client.request('GetStats')
        self.assertTrue(client.connected)
        self.assertFalse(client.reader.done())

    async def test_temporary_stream_start_delay_keeps_socket_then_stall_recovers(self):
        requests = 0
        async def fake_obs(request):
            nonlocal requests
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.send_json({'op': 0, 'd': {'rpcVersion': 1}})
            await ws.receive_json()
            await ws.send_json({'op': 2, 'd': {}})
            async for message in ws:
                requests += 1
                # One delayed request, then a normal reply, then a persistent stall.
                if requests == 2:
                    d = message.json()['d']
                    await ws.send_json({'op': 7, 'd': {'requestId': d['requestId'],
                        'requestStatus': {'result': True}, 'responseData': {}}})
            return ws
        server, session = await self.start_obs(fake_obs)
        client = ObsClient(session, lambda event: None, request_timeout=.03)
        self.addAsyncCleanup(client.close)
        await client.connect(server.port, '')
        with self.assertRaises(asyncio.TimeoutError):
            await client.request('GetStats')
        self.assertTrue(client.connected)
        await client.request('GetStats')
        self.assertEqual(client.request_timeouts, 0)
        for i in range(3):
            with self.assertRaises(asyncio.TimeoutError):
                await client.request('GetStats')
            self.assertEqual(client.connected, i < 2)
        self.assertIn('three consecutive', client.last_error)
        self.assertFalse(client.pending)
