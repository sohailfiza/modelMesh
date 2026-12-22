from fastapi import APIRouter

from app.api.gateway import chat, feedback, models, usage

router = APIRouter(prefix="/v1", tags=["gateway"])
router.include_router(chat.router)
router.include_router(models.router)
router.include_router(usage.router)
router.include_router(feedback.router)
