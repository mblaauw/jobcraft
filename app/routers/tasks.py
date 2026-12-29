"""Report assessment progress without reloading the vacancy list."""

from fastapi import APIRouter, Depends

from .. import store
from ..auth import require_user

router = APIRouter(dependencies=[Depends(require_user)])


@router.get("/api/beoordeling")
def api_matching():
    """Whether an assessment round runs. The list asks this instead of loading itself again
    every few seconds for as long as a round takes, which can be hours."""
    return {"running": store.meta_get("match_status", "idle") == "running"}
