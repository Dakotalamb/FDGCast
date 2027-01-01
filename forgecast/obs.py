import asyncio
import base64
import hashlib
import logging
import uuid
import aiohttp


def auth_response(password, salt, challenge):
    secret = base64.b64encode(hashlib.sha256((password+salt).encode()).digest()).decode()
    return base64.b64encode(hashlib.sha256((secret+challenge).encode()).digest()).decode()


log = logging.getLogger(__name__)


class ObsClient:
    def __init__(self, session, event_callback, request_timeout=8):
        self.session, self.event_callback = session, event_callback
        self.ws, self.reader = None, None
        self.pending = {}
        self.connected = False
        self.last_error = ''
        self.obs_version = ''
        self.close_code = None
        self.connect_lock = asyncio.Lock()
        self.request_timeout = request_timeout
        self.request_timeouts = 0

    async def connect(self, port, password):
        # Manual pairing and saved-connection recovery must never replace each
        # other's socket while a handshake is in progress.
        async with self.connect_lock:
            await self._connect(port, password)

    async def _connect(self, port, password):
        await self.close()
        try:
            self.ws = await self.session.ws_connect(f'http://127.0.0.1:{port}', heartbeat=20, max_msg_size=16 * 1024 * 1024)
            hello = await asyncio.wait_for(self.ws.receive_json(), 5)
            if hello.get('op') != 0:
                raise RuntimeError('Not an OBS WebSocket v5 server.')
            identify = dict(rpcVersion=1, eventSubscriptions=4 | 64)
            auth = hello['d'].get('authentication')
            if auth:
                identify['authentication'] = auth_response(password or '', auth['salt'], auth['challenge'])
            await self.ws.send_json(dict(op=1, d=identify))
            reply = await asyncio.wait_for(self.ws.receive_json(), 5)
            if reply.get('op') != 2:
                raise RuntimeError('OBS rejected authentication.')
        except BaseException:
            self.last_error = 'OBS handshake failed. Check the server port and authentication password.'
            if self.ws:
                await self.ws.close()
            raise
        self.connected = True
        self.last_error = ''
        self.obs_version = ''
        self.close_code = None
        self.request_timeouts = 0
        self.reader = asyncio.create_task(self.read(self.ws))

    async def read(self, ws):
        try:
            async for frame in ws:
                if frame.type == aiohttp.WSMsgType.ERROR:
                    self.last_error = 'OBS WebSocket transport failed (' + type(ws.exception()).__name__ + ').'
                    break
                if frame.type != aiohttp.WSMsgType.TEXT:
                    continue
                message = frame.json()
                d = message.get('d', {})
                if message.get('op') == 7:
                    future = self.pending.get(d.get('requestId'))
                    if future and not future.done():
                        if d['requestStatus']['result']:
                            future.set_result(d.get('responseData', {}))
                        else:
                            self.request_timeouts = 0
                            future.set_exception(RuntimeError('OBS request failed: '+str(d['requestStatus'].get('code'))))
                elif message.get('op') == 5:
                    # A UI/event consumer failure must not kill the transport.
                    try:
                        self.event_callback(d)
                    except Exception:
                        log.warning('OBS event handler failed (%s).', d.get('eventType', 'unknown'))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.last_error = 'OBS WebSocket reader failed (' + type(exc).__name__ + ').'
        finally:
            self.connected = False
            self.close_code = ws.close_code
            if not self.last_error:
                self.last_error = ('OBS WebSocket disconnected (code ' + str(ws.close_code) + ').'
                                   if ws.close_code else 'OBS WebSocket disconnected.')
            await ws.close()
            for future in list(self.pending.values()):
                if not future.done():
                    future.set_exception(ConnectionError('OBS disconnected.'))

    async def request(self, kind, data=None):
        if not self.connected:
            raise ConnectionError('Connect OBS first.')
        rid = uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self.pending[rid] = future
        try:
            await self.ws.send_json(dict(op=6, d=dict(requestType=kind, requestId=rid, requestData=data or {})))
            result = await asyncio.wait_for(future, self.request_timeout)
            self.request_timeouts = 0
            return result
        except asyncio.TimeoutError:
            # Starting an encoder can temporarily delay OBS. Require repeated
            # unanswered requests before recovering a genuinely stalled socket.
            # OBS request rejections never tear down a healthy transport.
            self.request_timeouts += 1
            if self.request_timeouts >= 3:
                self.last_error = 'OBS did not respond to three consecutive requests (last: ' + kind + ').'
                await self.close()
            raise
        finally:
            self.pending.pop(rid, None)

    async def close(self):
        if self.ws:
            await self.ws.close()
        if self.reader:
            self.reader.cancel()
            await asyncio.gather(self.reader, return_exceptions=True)
        self.connected = False
        self.obs_version = ''
