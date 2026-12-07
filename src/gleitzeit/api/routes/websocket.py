"""
WebSocket Routes for Real-Time Updates
"""

import logging
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from ..services.event_broadcaster import get_broadcaster
from ..token_auth import websocket_authorized

logger = logging.getLogger(__name__)

router = APIRouter()


@router.websocket("/ws/events")
async def websocket_events(websocket: WebSocket):
    """
    WebSocket endpoint for real-time workflow/task events

    Client can send subscription filters:
    {
        "action": "subscribe",
        "workflow_ids": ["workflow-123", "workflow-456"],
        "task_ids": ["task-789"]
    }

    Server sends events in format:
    {
        "type": "workflow_event",
        "workflow_id": "workflow-uuid",
        "task_id": "task-uuid",
        "event_type": "workflow.started|task.completed|...",
        "timestamp": "2025-10-02T10:30:00Z",
        "data": {...}
    }
    """
    if not websocket_authorized(websocket):
        await websocket.close(code=1008, reason="Missing or wrong API token")
        return

    broadcaster = get_broadcaster()

    try:
        # Accept WebSocket connection
        await websocket.accept()

        # The confirmation first, then events: added to the broadcaster before
        # it, a busy server's event could reach the client ahead of "connected"
        await websocket.send_json({
            "type": "connected",
            "message": "WebSocket connected successfully"
        })
        await broadcaster.add_client(websocket, [])

        # Listen for client messages
        while True:
            try:
                data = await websocket.receive_json()
            except WebSocketDisconnect:
                raise                      # the client went away - normal, not an error
            except ValueError:
                # not JSON: tell the client, keep the connection
                logger.warning("WebSocket message that is not JSON - ignored")
                await websocket.send_json({"type": "error", "message": "messages must be JSON"})
                continue
            if not isinstance(data, dict):
                await websocket.send_json({"type": "error", "message": "messages must be JSON objects"})
                continue

            try:
                if data.get("action") == "subscribe":
                    # Update client filters
                    filters = data.get("workflow_ids", []) + data.get("task_ids", [])
                    await broadcaster.update_filters(websocket, filters)

                    # Confirm subscription
                    await websocket.send_json({
                        "type": "subscription_updated",
                        "filters": filters
                    })

                elif data.get("action") == "ping":
                    # Respond to ping
                    await websocket.send_json({"type": "pong"})

            except WebSocketDisconnect:
                raise
            except Exception as e:
                logger.error(f"Error processing WebSocket message: {e}")
                break

    except WebSocketDisconnect:
        # every closed browser tab - it used to be logged as an ERROR (the
        # message loop caught the disconnect: "Error processing ...: (1000, '')")
        logger.debug("WebSocket client disconnected")
    except Exception as e:
        logger.error(f"WebSocket error: {e}")
    finally:
        # Remove client from broadcaster
        await broadcaster.remove_client(websocket)
