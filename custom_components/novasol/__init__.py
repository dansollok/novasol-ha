"""Novasol integration."""
from __future__ import annotations

import logging

import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady

from .api import AuthError, NovaSolApiClient
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_AUTH_PAYLOAD,
    CONF_COOKIES,
    CONF_PROPERTY_ID,
    CONF_REFRESH_TOKEN,
    CONF_TOKEN_EXPIRY,
    CONF_UNIT_ID,
    DOMAIN,
)
from .coordinator import NovaSolCoordinator, NovaSolStatsCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.CALENDAR, Platform.SENSOR, Platform.BINARY_SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    # Dedicated session (not the shared HA session) so the auth cookies and the
    # Drupal SSESS cookie live in a private jar, sent on every request —
    # including the /awaze-owner-login SSO bridge.
    session = aiohttp.ClientSession()
    try:
        return await _async_setup(hass, entry, session)
    except BaseException:
        await session.close()
        raise


async def _async_setup(
    hass: HomeAssistant, entry: ConfigEntry, session: aiohttp.ClientSession
) -> bool:
    client = NovaSolApiClient(
        session,
        entry.data[CONF_USERNAME],
        entry.data[CONF_PASSWORD],
    )

    # Resume the session persisted in the config entry.  No password login here:
    # Novasol requires an emailed MFA code for that, so it only happens in the
    # config / re-auth flow.
    client.load_tokens(
        entry.data.get(CONF_ACCESS_TOKEN, ""),
        entry.data.get(CONF_REFRESH_TOKEN, ""),
        entry.data.get(CONF_TOKEN_EXPIRY, 0.0),
        auth_payload=entry.data.get(CONF_AUTH_PAYLOAD),
        cookies=entry.data.get(CONF_COOKIES),
    )

    @callback
    def _persist_tokens(tokens: dict) -> None:
        """Write rotated tokens to the config entry so they survive HA restarts."""
        hass.config_entries.async_update_entry(entry, data={**entry.data, **tokens})

    client.on_tokens_updated = _persist_tokens

    try:
        await client.ensure_valid_token()
    except AuthError as exc:
        raise ConfigEntryAuthFailed(str(exc)) from exc
    except (aiohttp.ClientError, TimeoutError) as exc:
        raise ConfigEntryNotReady(f"Cannot reach Novasol: {exc}") from exc

    coordinator = NovaSolCoordinator(
        hass,
        entry,
        client,
        property_id=entry.data[CONF_PROPERTY_ID],
        unit_id=entry.data[CONF_UNIT_ID],
    )
    await coordinator.async_config_entry_first_refresh()

    stats_coordinator = NovaSolStatsCoordinator(
        hass,
        entry,
        client,
        property_id=entry.data[CONF_PROPERTY_ID],
    )
    await stats_coordinator.async_config_entry_first_refresh()

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        "bookings": coordinator,
        "stats":    stats_coordinator,
        "session":  session,
    }
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        data = hass.data[DOMAIN].pop(entry.entry_id, {})
        await data["session"].close()
    return unloaded
