from fastapi import APIRouter

from app.api.gateway import chat, models

router = APIRouter(prefix="/v1", tags=["gateway"])
router.include_router(chat.router)
router.include_router(models.router)
