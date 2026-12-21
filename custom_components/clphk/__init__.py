import asyncio
import logging

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr, entity_registry as er

from .const import (
    CONF_DOMAIN,
    get_reauth_notification,
)

_LOGGER = logging.getLogger(__name__)


async def _async_cleanup_orphaned_devices(hass: HomeAssistant, entry_id: str) -> None:
    """Remove any devices belonging to this config entry that have no entities."""
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    devices = dr.async_entries_for_config_entry(dev_reg, entry_id)
    for dev in devices:
        entities = er.async_entries_for_device(ent_reg, dev.id)
        if not entities:
            _LOGGER.info(
                "Removing orphaned CLP device without entities: %s (id: %s)",
                dev.name,
                dev.id,
            )
            dev_reg.async_remove_device(dev.id)


async def async_setup(hass: HomeAssistant, config: dict):
    hass.data.setdefault(CONF_DOMAIN, {})

    async def handle_refresh_tariff(call):
        for entry_data in hass.data.get(CONF_DOMAIN, {}).values():
            if isinstance(entry_data, dict):
                sensors = entry_data.get("sensors", [])
                for sensor in sensors:
                    if hasattr(sensor, "async_fetch_monthly_tariff"):
                        await sensor.async_fetch_monthly_tariff(force=True)
                        if getattr(sensor, "hass", None):
                            sensor.async_write_ha_state()
                        for sub in getattr(sensor, "_sub_sensors", []):
                            if getattr(sub, "hass", None):
                                sub.async_write_ha_state()

    hass.services.async_register(CONF_DOMAIN, "refresh_tariff", handle_refresh_tariff)
    return True


async def async_setup_entry(hass: HomeAssistant, entry):
    access_token = (entry.data.get("access_token") or "").strip()
    refresh_token = (entry.data.get("refresh_token") or "").strip()
    if not access_token or not refresh_token:
        title, message = get_reauth_notification(
            getattr(getattr(hass, "config", None), "language", None),
            entry.title or "CLP",
        )
        try:
            await hass.services.async_call(
                "persistent_notification",
                "create",
                {
                    "title": title,
                    "message": message,
                    "notification_id": f"clphk_auth_failed_{entry.entry_id}",
                },
                blocking=False,
            )
        except Exception:
            _LOGGER.debug("Could not create persistent notification during reauth setup check.")
        raise ConfigEntryAuthFailed(
            "CLP credentials are missing or expired. Please re-authenticate your CLP account."
        )

    hass.data.setdefault(CONF_DOMAIN, {})
    hass.data[CONF_DOMAIN][entry.entry_id] = {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "access_token_expiry_time": entry.data.get("access_token_expiry_time"),
        "token_lock": asyncio.Lock(),
        "auth_fail_count": 0,
        "last_auth_fail_ts": None,
        "fatal_notified": False,
        "sensors": [],
        "options": dict(entry.options),
    }
    # Keep top-level keys for backwards compatibility with any external calls
    hass.data[CONF_DOMAIN]["access_token"] = access_token
    hass.data[CONF_DOMAIN]["refresh_token"] = refresh_token
    hass.data[CONF_DOMAIN]["access_token_expiry_time"] = entry.data.get("access_token_expiry_time")
    hass.data[CONF_DOMAIN]["token_lock"] = hass.data[CONF_DOMAIN][entry.entry_id]["token_lock"]

    # Register update listener so options flow updates take effect immediately
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))

    await hass.config_entries.async_forward_entry_setups(entry, ["sensor"])
    await _async_cleanup_orphaned_devices(hass, entry.entry_id)

    try:
        await hass.services.async_call(
            "persistent_notification",
            "dismiss",
            {"notification_id": f"clphk_auth_failed_{entry.entry_id}"},
            blocking=False,
        )
    except Exception:
        pass
    return True


async def async_unload_entry(hass: HomeAssistant, entry):
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, ["sensor"])
    if unload_ok and CONF_DOMAIN in hass.data:
        hass.data[CONF_DOMAIN].pop(entry.entry_id, None)
    return unload_ok


async def async_reload_entry(hass: HomeAssistant, entry):
    """Reload config entry when options change."""
    domain_data = hass.data.get(CONF_DOMAIN, {}).get(entry.entry_id, {})
    old_options = domain_data.get("options")
    # If options didn't change (e.g. only data/tokens were updated by background refresh), skip reload
    if old_options is not None and old_options == dict(entry.options):
        _LOGGER.debug("Entry data updated (tokens persisted) without options change; skipping reload.")
        return
    await hass.config_entries.async_reload(entry.entry_id)
