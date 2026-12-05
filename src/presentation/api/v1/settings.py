from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from src.infrastructure.database import get_db
from src.infrastructure.models.settings_model import SettingsModel
from src.application.dtos.settings_schemas import SystemSettingsSchema
from src.application.dtos.response_wrapper import success_response
from src.presentation.auth_dependencies import require_roles, ROLE_SUPER_ADMIN, ROLE_MANAGER

router = APIRouter(prefix="/settings", tags=["Settings"])


async def get_or_create_settings(session: AsyncSession) -> SettingsModel:
    result = await session.execute(select(SettingsModel).where(SettingsModel.id == "1"))
    settings = result.scalar_one_or_none()
    if not settings:
        settings = SettingsModel(id="1")
        session.add(settings)
        await session.flush()
        await session.refresh(settings)
    return settings


@router.get("", summary="Get system settings")
async def get_settings(session: AsyncSession = Depends(get_db)):
    settings = await get_or_create_settings(session)
    return success_response(
        data=SystemSettingsSchema.model_validate(settings).model_dump(),
        message="System settings retrieved"
    )


@router.put(
    "",
    summary="Update system settings",
    dependencies=[Depends(require_roles(ROLE_SUPER_ADMIN, ROLE_MANAGER))],
)
async def update_settings(
    payload: SystemSettingsSchema,
    session: AsyncSession = Depends(get_db)
):
    settings = await get_or_create_settings(session)
    
    settings.email_notifications = payload.email_notifications
    settings.whatsapp_notifications = payload.whatsapp_notifications
    settings.sla_warning_days = payload.sla_warning_days
    settings.auto_escalation = payload.auto_escalation
    settings.auto_escalate_days = payload.auto_escalate_days
    settings.escalation_manager_id = payload.escalation_manager_id
    settings.approval_threshold = payload.approval_threshold
    # Preserve internal AI & plugin config keys stored in department_reviewers
    merged_reviewers = dict(payload.department_reviewers or {})
    if isinstance(settings.department_reviewers, dict):
        for reserved_key in (
            "__ai_integration_config__",
            "__n8n_plugin_config__",
            "__google_drive_plugin_config__",
        ):
            if reserved_key in settings.department_reviewers:
                merged_reviewers[reserved_key] = settings.department_reviewers[reserved_key]
    settings.department_reviewers = merged_reviewers
    settings.milestone_durations = payload.milestone_durations
    settings.ai_sensitivity = payload.ai_sensitivity
    settings.theme = payload.theme
    
    await session.flush()
    return success_response(
        data=SystemSettingsSchema.model_validate(settings).model_dump(),
        message="System settings updated"
    )
