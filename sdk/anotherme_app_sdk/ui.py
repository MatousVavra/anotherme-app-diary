"""The shell's bootstrap route: identity, mount prefix and the app's view names."""

from __future__ import annotations

from collections.abc import Sequence

from fastapi import APIRouter

from .config import Config


def ui_config_router(config: Config, views: Sequence[str]) -> APIRouter:
    """One read that tells the static shell who it is and where it is mounted."""
    router = APIRouter()

    @router.get("/api/v1/ui/config")
    async def ui_config() -> dict:
        return {
            "app_id": config.app_id,
            "root_path": config.root_path,
            "views": list(views),
        }

    return router
