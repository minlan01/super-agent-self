"""Memory layer endpoints — read/write the layered memory files.

GET  /api/v1/memory/layer/{layer}   → {"content": "..."}
POST /api/v1/memory/layer/{layer}   ← {"content": "..."}
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

logger = logging.getLogger(__name__)
router = APIRouter()

_VALID_LAYERS = {"identity", "user", "memory", "context"}


def _get_memory():
    import os

    data_dir = os.environ.get("ZCODE_DATA_DIR")
    if not data_dir:
        raise HTTPException(status_code=503, detail="ZCODE_DATA_DIR not set")
    from packages.memory.layered_memory import LayeredMemory

    return LayeredMemory(data_dir)


class MemoryLayerContent(BaseModel):
    content: str


@router.get("/layer/{layer}")
async def read_memory_layer(layer: str):
    """Read a memory layer file."""
    if layer not in _VALID_LAYERS:
        raise HTTPException(status_code=400, detail=f"Invalid layer: {layer}")
    mem = _get_memory()
    return {"layer": layer, "content": mem.read(layer)}


@router.post("/layer/{layer}")
async def write_memory_layer(layer: str, body: MemoryLayerContent):
    """Write (overwrite) a memory layer file."""
    if layer not in _VALID_LAYERS:
        raise HTTPException(status_code=400, detail=f"Invalid layer: {layer}")
    mem = _get_memory()
    ok = mem.write(layer, body.content)
    if not ok:
        raise HTTPException(status_code=500, detail="Failed to write memory layer")
    return {"layer": layer, "saved": True, "size": len(body.content)}
