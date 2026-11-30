"""Search endpoint — full-text search across tasks and conversations.

GET /api/v1/system/search?q=keyword → matching tasks + conversations
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, Query
from sqlalchemy import or_

from packages.db.models import Task
from packages.db.session import get_db
from fastapi import Depends
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("")
async def search(
    q: str = Query(..., min_length=1, max_length=200),
    db: Session = Depends(get_db),
):
    """Search tasks by goal text."""
    pattern = "%" + q + "%"
    tasks = (
        db.query(Task)
        .filter(or_(Task.goal.ilike(pattern), Task.id.ilike(pattern)))
        .order_by(Task.created_at.desc())
        .limit(20)
        .all()
    )

    return {
        "query": q,
        "tasks": [
            {
                "id": t.id,
                "goal": t.goal,
                "status": t.status,
                "created_at": t.created_at.isoformat() if t.created_at else None,
            }
            for t in tasks
        ],
        "total": len(tasks),
    }
