# coding: utf-8
"""Anonymous signed visitor sessions and bounded request bodies."""
import hashlib
import hmac
import secrets
import time
from fastapi.responses import JSONResponse

COOKIE = 'settlement_visitor'
MAX_AGE = 30 * 24 * 3600
MAX_UPLOAD = 4_000_000
MAX_REQUEST = 4_100_000  # Multipart envelope included; below Vercel's 4.5 MB cap.


def session(cookie, secret):
    if cookie and len(cookie) < 200:
        parts = cookie.split('.')
        if len(parts) == 3:
            owner, stamp, signature = parts
            payload = owner + '.' + stamp
            expected = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
            try:
                age = int(time.time()) - int(stamp)
                valid = (0 <= age < MAX_AGE and len(owner) == 48 and all(c in '0123456789abcdef' for c in owner)
                         and len(signature) == 64 and all(c in '0123456789abcdef' for c in signature))
            except ValueError:
                valid = False
            if valid and hmac.compare_digest(expected, signature):
                return owner, cookie
    owner = secrets.token_hex(24)
    payload = owner + '.' + str(int(time.time()))
    return owner, payload + '.' + hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()


class BodyLimitMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http' or scope['method'] not in ('POST','PUT','PATCH','DELETE'):
            return await self.app(scope, receive, send)
        total = 0
        chunks = []
        while True:
            message = await receive()
            if message['type'] == 'http.disconnect':
                return
            total += len(message.get('body', b''))
            if total > MAX_REQUEST:
                return await JSONResponse({'message':'三个文件合计不能超过 4 MB。'}, status_code=413)(scope, receive, send)
            chunks.append(message.get('body', b''))
            if not message.get('more_body', False):
                break
        body = b''.join(chunks)
        sent = False
        async def bounded_receive():
            nonlocal sent
            if not sent:
                sent = True
                return {'type':'http.request','body':body,'more_body':False}
            return await receive()
        await self.app(scope, bounded_receive, send)
