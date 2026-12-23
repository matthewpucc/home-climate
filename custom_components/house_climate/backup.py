"""Refresh optional history without blocking Home Assistant backups."""
import logging

from homeassistant.components import persistent_notification

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
_NOTICE_ID = "house_climate_thermal_snapshot_backup"


def _notify(hass, message=None):
    """Reporting must not become another reason to abort a core backup."""
    try:
        if message is None:
            persistent_notification.async_dismiss(hass, _NOTICE_ID)
        else:
            persistent_notification.async_create(
                hass, message, title="Home Climate thermal history backup degraded",
                notification_id=_NOTICE_ID)
    except Exception as exc:
        _LOGGER.warning("Could not update thermal snapshot backup notice: %s",
                        type(exc).__name__)


async def async_pre_backup(hass):
    history = getattr(hass.data.get(DOMAIN), "thermal_storage", None)
    if history is None:
        return
    try:
        await history.async_pre_backup()
    except Exception as exc:
        # Snapshot publication is atomic; never remove or replace history here.
        # The excluded working database remains authoritative on this host.
        # A Core backup is still valuable even if optional history is stale
        # or absent; do not claim that a fresh history snapshot was captured.
        message = (
            f"Could not refresh thermal history snapshot ({type(exc).__name__}). "
            "Home Assistant backup can proceed. Any previously published "
            "snapshot is retained; thermal history in this backup may be "
            "stale or missing. Live history has not been removed."
        )
        _LOGGER.warning("%s", message)
        _notify(hass, message)
    else:
        _notify(hass)


async def async_post_backup(hass):
    """There is no writer lock/fence for a missing or delayed post to release."""
