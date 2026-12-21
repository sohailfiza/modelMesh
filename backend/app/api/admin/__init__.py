from fastapi import APIRouter

from app.api.admin import auth, organizations, projects

router = APIRouter(prefix="/admin/v1")
router.include_router(auth.router)
router.include_router(auth.users_router)
router.include_router(organizations.router)
router.include_router(projects.router)
