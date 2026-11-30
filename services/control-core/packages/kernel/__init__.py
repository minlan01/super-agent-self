"""SuperSelf Agent Kernel — v2.0 core architecture.

Three-layer kernel inspired by Codex, Pi, Hermes, and OpenClaw:
- Turn System: conversation lifecycle with pause/resume/cancel/fork
- Event Bus: structured events with SSE real-time streaming
- Tool Router: dynamic registration with parallel execution
- Platform: cross-platform utilities (Windows/Linux/macOS)
"""

from packages.kernel.event_bus import (
    Event,
    EventBus,
    EventType,
    get_event_bus,
)
from packages.kernel.platform import Platform
from packages.kernel.tool_router import (
    ExecutionResult,
    StepSpec,
    ToolRouter,
    ToolSpec,
    get_tool_router,
)
from packages.kernel.turn import (
    Session,
    Turn,
    TurnContext,
    TurnManager,
    TurnStatus,
    get_turn_manager,
)

__all__ = [
    # Turn System
    "Turn",
    "TurnStatus",
    "TurnContext",
    "TurnManager",
    "Session",
    "get_turn_manager",
    # Event Bus
    "Event",
    "EventBus",
    "EventType",
    "get_event_bus",
    # Tool Router
    "ToolRouter",
    "ToolSpec",
    "StepSpec",
    "ExecutionResult",
    "get_tool_router",
    # Platform
    "Platform",
]

__version__ = "2.0.0"
