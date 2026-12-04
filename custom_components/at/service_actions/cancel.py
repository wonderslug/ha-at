"""The at.cancel action."""

from typing import TYPE_CHECKING

from custom_components.at.core.errors import JobStateError
from custom_components.at.core.models import Via
from homeassistant.helpers import config_validation as cv

from .common import async_get_job, async_get_manager, async_is_admin, async_require_admin, job_not_pending

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse


async def async_handle_cancel(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    """
    Cancel pending jobs by id, or every pending job; a raw action needs an administrator.

    With ``all``, a non-administrator's call cancels what it may and leaves the raw-action jobs alone; given ids,
    one raw-action job among them refuses the whole call before anything is cancelled.

    Returns:
        The ids that were cancelled, and the ids ``all`` left alone.

    """
    manager = async_get_manager(hass)
    skipped: list[str] = []
    if call.data.get("all"):
        pending = manager.pending()
        if await async_is_admin(hass, call.context):
            ids = [job.id for job in pending]
        else:
            ids = [job.id for job in pending if not job.raw_action]
            skipped = [job.id for job in pending if job.raw_action]
    else:
        ids = cv.ensure_list(call.data["job_id"])
        jobs = [async_get_job(manager, job_id) for job_id in ids]
        if any(job.raw_action for job in jobs):
            await async_require_admin(hass, call.context)
    for job_id in ids:
        async_get_job(manager, job_id, pending=True)
    try:
        cancelled = await manager.async_cancel_many(ids, str(Via.SERVICE), call.context)
    except JobStateError as err:
        raise job_not_pending(", ".join(ids)) from err
    return {"cancelled": [job.id for job in cancelled], "skipped": [*skipped]}
