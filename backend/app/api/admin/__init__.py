from fastapi import APIRouter

from app.api.admin import (
    analytics,
    auth,
    cache,
    catalog,
    evaluation,
    experiments,
    limits,
    organizations,
    policies,
    projects,
    prompts,
    system,
)

router = APIRouter(prefix="/admin/v1")
router.include_router(auth.router)
router.include_router(auth.users_router)
router.include_router(organizations.router)
router.include_router(projects.router)
router.include_router(catalog.router)
router.include_router(policies.router)
router.include_router(policies.platform_router)
router.include_router(limits.router)
router.include_router(limits.platform_router)
router.include_router(analytics.router)
router.include_router(cache.router)
router.include_router(evaluation.router)
router.include_router(prompts.router)
router.include_router(experiments.router)
router.include_router(system.router)
