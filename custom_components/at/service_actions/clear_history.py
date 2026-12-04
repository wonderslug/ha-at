"""The at.clear_history action."""

from typing import TYPE_CHECKING

from .common import async_get_manager, async_require_admin

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse


async def async_handle_clear_history(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    """
    Delete every finished job; this needs an administrator.

    Returns:
        How many jobs were removed.

    """
    manager = async_get_manager(hass)
    await async_require_admin(hass, call.context)
    return {"removed": await manager.async_clear_history()}
