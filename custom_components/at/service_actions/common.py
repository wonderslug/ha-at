"""Helpers shared by the service action handlers."""

from typing import TYPE_CHECKING

from custom_components.at.const import DOMAIN
from custom_components.at.core.errors import JobNotFound
from custom_components.at.core.models import Job, JobStatus
from homeassistant.exceptions import ServiceValidationError, Unauthorized

if TYPE_CHECKING:
    from custom_components.at.core.manager import JobManager
    from homeassistant.core import Context, HomeAssistant


def async_get_manager(hass: HomeAssistant) -> JobManager:
    """
    Return the job manager of the loaded config entry.

    Raises:
        ServiceValidationError: no entry is loaded.

    """
    for entry in hass.config_entries.async_loaded_entries(DOMAIN):
        return entry.runtime_data.manager
    raise ServiceValidationError(translation_domain=DOMAIN, translation_key="not_loaded")


async def async_is_admin(hass: HomeAssistant, context: Context | None) -> bool:
    """Return whether a call may do what needs an administrator; a call with no user (an automation or script) may."""
    if context is None or context.user_id is None:
        return True
    user = await hass.auth.async_get_user(context.user_id)
    return user is not None and user.is_admin


async def async_require_admin(hass: HomeAssistant, context: Context | None) -> None:
    """
    Reject a call made by a user who is not an administrator.

    A call with no context or no user (an automation or script) is allowed.

    Raises:
        Unauthorized: the calling user is not an administrator.

    """
    if not await async_is_admin(hass, context):
        raise Unauthorized(context=context)


def async_get_job(manager: JobManager, job_id: str, *, pending: bool = False) -> Job:
    """
    Return a job, with translated errors.

    Raises:
        ServiceValidationError: no job has this id, or ``pending`` is set and it is not pending.

    """
    try:
        job = manager.get(job_id)
    except JobNotFound as err:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="job_not_found", translation_placeholders={"job_id": job_id}
        ) from err
    if pending and job.status is not JobStatus.PENDING:
        raise job_not_pending(job_id)
    return job


def job_not_pending(job_id: str) -> ServiceValidationError:
    """Return the error for a job that can't be changed because it is not waiting."""
    return ServiceValidationError(
        translation_domain=DOMAIN, translation_key="job_not_pending", translation_placeholders={"job_id": job_id}
    )
