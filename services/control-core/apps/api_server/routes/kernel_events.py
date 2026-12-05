"""Kernel Events API — SSE endpoint + Turn management endpoints.

New v2.0 endpoints that expose the kernel's EventBus and TurnManager
via SSE for real-time frontend updates.
"""

from __future__ import annotations

import json
import logging

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from apps.api_server.dependencies import require_permission
from packages.kernel.event_bus import Event, EventType, get_event_bus
from packages.kernel.turn import TurnStatus, get_turn_manager

logger = logging.getLogger(__name__)
router = APIRouter(dependencies=[Depends(require_permission("chat", "read"))])


# ── SSE Event Stream ────────────────────────────────────────────────

@router.get("/events/{session_id}")
async def sse_events(session_id: str):
    """Server-Sent Events stream for real-time kernel events.

    Frontend usage:
        const es = new EventSource('/api/v1/kernel/events/{sessionId}');
        es.onmessage = (e) => {
            const event = JSON.parse(e.data);
            switch(event.type) {
                case 'llm.token': appendText(event.data.token); break;
                case 'tool.started': showToolCard(event.data); break;
                case 'turn.completed': showDelivery(event.data); break;
            }
        };
    """
    bus = get_event_bus()

    return StreamingResponse(
        bus.sse_stream(session_id),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # Disable nginx buffering
        },
    )


# ── Turn Management ─────────────────────────────────────────────────

@router.get("/turns/{session_id}")
async def list_turns(session_id: str):
    """List all turns in a session."""
    mgr = get_turn_manager()
    turns = mgr.get_turn_history(session_id)
    return {
        "session_id": session_id,
        "total": len(turns),
        "turns": [t.to_dict() for t in turns[-20:]],
    }


@router.post("/turns/{turn_id}/cancel", dependencies=[Depends(require_permission("chat", "write"))])
async def cancel_turn(turn_id: str):
    """Cancel a running or paused turn."""
    mgr = get_turn_manager()
    success = await mgr.cancel_turn(turn_id)
    if not success:
        raise HTTPException(status_code=400, detail="Turn not found or already terminal")
    return {"cancelled": True, "turn_id": turn_id}


@router.post("/turns/{turn_id}/resume", dependencies=[Depends(require_permission("chat", "write"))])
async def resume_turn(turn_id: str):
    """Resume a paused turn (e.g., after approval)."""
    mgr = get_turn_manager()
    success = mgr.resume_turn(turn_id)
    if not success:
        raise HTTPException(status_code=400, detail="Turn not found or not paused")
    return {"resumed": True, "turn_id": turn_id}


@router.post("/turns/{turn_id}/fork", dependencies=[Depends(require_permission("chat", "write"))])
async def fork_turn(turn_id: str):
    """Fork a turn — create a new turn with same input but fresh context."""
    mgr = get_turn_manager()
    fork = mgr.fork_turn(turn_id)
    if not fork:
        raise HTTPException(status_code=404, detail="Turn not found")
    return {"forked": True, "new_turn_id": fork.id, "parent_turn_id": turn_id}


# ── Kernel Stats ────────────────────────────────────────────────────

@router.get("/stats")
async def kernel_stats():
    """Get kernel statistics (turns, events, tools)."""
    mgr = get_turn_manager()
    bus = get_event_bus()

    from packages.kernel.tool_router import get_tool_router
    router_instance = get_tool_router()

    return {
        "turns": mgr.get_stats(),
        "events": bus.get_stats(),
        "tools": router_instance.stats(),
    }
