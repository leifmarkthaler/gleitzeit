"""
Event Broadcaster Service for WebSocket Support

Subscribes to Redis Pub/Sub and broadcasts workflow/task events to WebSocket clients.
"""

import json
import asyncio
import logging
from typing import Set, Dict, List, Optional
from fastapi import WebSocket
from ...core.safe_url import safe_url

logger = logging.getLogger(__name__)

# Global broadcaster instance
_broadcaster: Optional['EventBroadcaster'] = None


class EventBroadcaster:
    """
    Subscribes to Redis Pub/Sub and broadcasts to WebSocket clients
    """

    def __init__(self, redis_url: str):
        """
        Initialize EventBroadcaster with redis_url.

        Creates its own dedicated Redis connection to avoid conflicts
        with the worker's connection.

        Args:
            redis_url: Redis connection URL (e.g., "redis://localhost:6379")
        """
        self.redis_url = redis_url
        self.redis = None  # Will be created in start()
        self.pubsub = None
        self.active_connections: Set[WebSocket] = set()
        self.subscription_filters: Dict[WebSocket, Set[str]] = {}
        self._listen_task: Optional[asyncio.Task] = None
        self._running = False

    async def start(self):
        """Subscribe to Redis pub/sub channel"""
        import redis.asyncio as aioredis

        logger.info(f"Starting EventBroadcaster with redis_url={safe_url(self.redis_url)}")

        # Create dedicated Redis connection for pubsub
        # This avoids connection reuse issues with the worker's Redis instance
        self.redis = await aioredis.from_url(self.redis_url)
        logger.info("EventBroadcaster created dedicated Redis connection")

        # Create pubsub instance
        self.pubsub = self.redis.pubsub()
        logger.info("EventBroadcaster created pubsub instance")

        # Subscribe to gleitzeit events channel
        await self.pubsub.subscribe('gleitzeit:events')
        logger.info("EventBroadcaster subscribed to gleitzeit:events")

        # Start listening task
        self._running = True
        self._listen_task = asyncio.create_task(self._listen_to_redis())

        logger.info("EventBroadcaster started and listening to gleitzeit:events")

    async def stop(self):
        """Cleanup pub/sub subscription"""
        logger.info("Stopping EventBroadcaster...")

        self._running = False

        if self._listen_task:
            self._listen_task.cancel()
            try:
                await self._listen_task
            except asyncio.CancelledError:
                pass

        if self.pubsub:
            await self.pubsub.unsubscribe('gleitzeit:events')
            await self.pubsub.close()

        # Close all active connections
        for websocket in list(self.active_connections):
            try:
                await websocket.close()
            except Exception as e:
                logger.error(f"Error closing WebSocket: {e}")

        self.active_connections.clear()
        self.subscription_filters.clear()

        logger.info("EventBroadcaster stopped")

    async def _listen_to_redis(self):
        """Background task to listen to Redis pub/sub"""
        try:
            while self._running:
                try:
                    message = await self.pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)

                    if message and message['type'] == 'message':
                        # Parse event data
                        event_data = json.loads(message['data'].decode() if isinstance(message['data'], bytes) else message['data'])

                        logger.debug(f"Received event from Redis: {event_data.get('event_type')}")

                        # Broadcast to connected clients
                        await self.broadcast_event(event_data)

                except asyncio.TimeoutError:
                    continue
                except Exception as e:
                    logger.error(f"Error processing Redis message: {e}")

        except asyncio.CancelledError:
            logger.info("Redis listener task cancelled")
        except Exception as e:
            logger.error(f"Fatal error in Redis listener: {e}")

    SEND_TIMEOUT = 5.0     # seconds a client may take for one event before it is dropped

    async def broadcast_event(self, event: dict):
        """Broadcast event to subscribed WebSocket clients - to a snapshot of
        them, concurrently, each within SEND_TIMEOUT: iterating the live set
        while a client's route removed it raised "set changed size" and the
        event was lost for every other client; one slow client held all others
        and the Redis listener (adversarial audit E11)."""
        targets = []
        for websocket in list(self.active_connections):
            filters = self.subscription_filters.get(websocket, set())
            if filters and not (event.get('workflow_id') in filters or event.get('task_id') in filters):
                continue
            targets.append(websocket)
        if not targets:
            return

        async def send(websocket):
            try:
                await asyncio.wait_for(websocket.send_json(event), self.SEND_TIMEOUT)
                return None
            except Exception as e:                      # gone, broken or too slow
                logger.warning(f"Dropping a WebSocket client: {type(e).__name__}: {e}")
                return websocket

        for gone in await asyncio.gather(*(send(w) for w in targets)):
            if gone is not None and gone in self.active_connections:
                await self.remove_client(gone)

    async def add_client(self, websocket: WebSocket, filters: Optional[List[str]] = None):
        """Add WebSocket client with optional workflow/task filters"""
        self.active_connections.add(websocket)

        if filters:
            self.subscription_filters[websocket] = set(filters)
        else:
            self.subscription_filters[websocket] = set()

        logger.info(f"WebSocket client connected. Total: {len(self.active_connections)}, Filters: {filters or 'none'}")

    async def update_filters(self, websocket: WebSocket, filters: List[str]):
        """Update client subscription filters"""
        if websocket in self.active_connections:
            self.subscription_filters[websocket] = set(filters)
            logger.debug(f"Updated filters for WebSocket: {filters}")

    async def remove_client(self, websocket: WebSocket):
        """Remove WebSocket client"""
        self.active_connections.discard(websocket)
        self.subscription_filters.pop(websocket, None)
        logger.info(f"WebSocket client disconnected. Total: {len(self.active_connections)}")


def get_broadcaster() -> EventBroadcaster:
    """Get global broadcaster instance"""
    if _broadcaster is None:
        raise RuntimeError("EventBroadcaster not initialized. Call set_broadcaster() first.")
    return _broadcaster


def set_broadcaster(broadcaster: EventBroadcaster):
    """Set global broadcaster instance"""
    global _broadcaster
    _broadcaster = broadcaster
