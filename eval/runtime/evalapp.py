"""The service's own app plus one fault hook: crash after cleanup commits, before the ack leaves."""
import os

from main import app as service

armed = False


async def app(scope, receive, send):
    global armed
    if scope["type"] != "http":
        return await service(scope, receive, send)
    if scope["path"] == "/_eval/crash-next-delete":
        armed = True
        await send({"type": "http.response.start", "status": 200, "headers": []})
        return await send({"type": "http.response.body", "body": b"armed"})
    if armed and scope["method"] == "DELETE":
        async def crash(message):
            # The handler has returned (its transaction committed); nothing was sent yet.
            if message["type"] == "http.response.start" and message["status"] < 300:
                os._exit(137)
            await send(message)

        return await service(scope, receive, crash)
    return await service(scope, receive, send)
