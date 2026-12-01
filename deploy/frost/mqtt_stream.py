"""An MQTT topic of FROST-Server as the stand-in's ``/mqtt`` serves it: one published entity per line (§9.2).

``await Topic.open(host, port, user, password, topic)`` subscribes with the account's credentials and returns a
``Topic`` with ``status`` (200 once subscribed; 401 if the broker refuses the credentials; 403 if it refuses the
subscription; 0 if nothing answers), ``await next_line(timeout)``, ``chunks()`` (an async iterator of NDJSON
bytes, what ``csmodel.Api`` reads) and ``await close()``.

FROST is set with ``auth_mqtt_fineGrainedAuth=true`` (``frost.env``): each account gets only what its Projects let
it read, on topics prefixed with its own key. The prefix is the broker's business; the payload is the entity.
"""
from __future__ import annotations

import asyncio
import itertools
import time

import paho.mqtt.client as mqtt

_ids = itertools.count(1)


class Topic:
    def __init__(self):
        self.status = None
        self.queue: asyncio.Queue = asyncio.Queue()
        self.client: mqtt.Client | None = None

    @classmethod
    async def open(cls, host: str, port: int, user: str, password: str, topic: str, timeout: float = 10.0) -> "Topic":
        t = cls()
        loop = asyncio.get_running_loop()
        done = loop.create_future()

        def settle(status):
            if not done.done():
                done.set_result(status)

        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"barge-{user}-{next(_ids)}-{time.time_ns()}")
        c.username_pw_set(user, password)

        def on_connect(cl, ud, flags, rc, props=None):
            if rc.is_failure:
                loop.call_soon_threadsafe(settle, 401 if rc.value in (134, 135, 4, 5) else 403)
            else:
                cl.subscribe(topic, qos=0)

        def on_subscribe(cl, ud, mid, rcs, props=None):
            loop.call_soon_threadsafe(settle, 403 if any(r.is_failure for r in rcs) else 200)

        def on_message(cl, ud, m):
            loop.call_soon_threadsafe(t.queue.put_nowait, m.payload.decode("utf-8", "replace"))

        def on_disconnect(cl, ud, flags, rc, props=None):
            loop.call_soon_threadsafe(t.queue.put_nowait, None)
            loop.call_soon_threadsafe(settle, 0)

        c.on_connect, c.on_subscribe, c.on_message, c.on_disconnect = on_connect, on_subscribe, on_message, on_disconnect
        try:
            c.connect(host, port, keepalive=30)
        except OSError:
            t.status = 0
            return t
        c.loop_start()
        t.client = c
        try:
            t.status = await asyncio.wait_for(done, timeout)
        except asyncio.TimeoutError:
            t.status = 0
        if t.status != 200:
            await t.close()
        return t

    async def next_line(self, timeout: float = 10.0):
        try:
            line = await asyncio.wait_for(self.queue.get(), timeout)
        except asyncio.TimeoutError:
            return None
        return None if line is None else line.strip()

    async def chunks(self):
        while True:
            line = await self.queue.get()
            if line is None:
                return
            yield (line.strip() + "\n").encode()

    async def close(self):
        c, self.client = self.client, None
        if c is not None:
            c.disconnect()
            c.loop_stop()
