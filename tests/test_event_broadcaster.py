"""The event broadcaster (api/services/event_broadcaster.py) - adversarial
audit E11: one client's disconnect or slow socket must not cost the others."""

import asyncio

from gleitzeit.api.services.event_broadcaster import EventBroadcaster


class Client:
    def __init__(self, broadcaster=None, leaves=False, slow=0.0, fails=False):
        self.got, self.broadcaster, self.leaves, self.slow, self.fails = [], broadcaster, leaves, slow, fails

    async def send_json(self, event):
        if self.slow:
            await asyncio.sleep(self.slow)
        if self.fails:
            raise ConnectionError("gone")
        self.got.append(event)
        if self.leaves:                                # its route's finally: remove_client
            await self.broadcaster.remove_client(self)


def make():
    b = EventBroadcaster.__new__(EventBroadcaster)
    b.active_connections, b.subscription_filters = set(), {}
    return b


async def test_a_client_leaving_during_a_broadcast_does_not_drop_the_event_for_the_others():
    b = make()
    clients = [Client(b, leaves=(i == 0)) for i in range(5)]
    for c in clients:
        await b.add_client(c)
    await b.broadcast_event({"event_type": "x", "workflow_id": "w"})
    assert all(c.got for c in clients[1:])             # set changed size during iteration: they got none


async def test_a_slow_or_broken_client_does_not_hold_the_others():
    b = make()
    slow, broken, fine = Client(slow=30), Client(fails=True), Client()
    for c in (slow, broken, fine):
        await b.add_client(c)
    await asyncio.wait_for(b.broadcast_event({"event_type": "x"}), 10)
    assert fine.got and broken not in b.active_connections
