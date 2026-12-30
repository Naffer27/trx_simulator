"""A one-shot WebSocket health check with no subscription, payload or account."""
async def probe(scope, receive, send):
    if (await receive())["type"] == "websocket.connect":
        await send({"type": "websocket.accept"})
        await send({"type": "websocket.close", "code": 1000})
