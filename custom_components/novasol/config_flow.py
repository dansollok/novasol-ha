"""Config flow for Novasol integration (with email MFA and re-auth)."""
from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import aiohttp
import voluptuous as vol

from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntry, ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import AuthError, MfaError, MfaRequired, NovaSolApiClient
from .const import (
    CONF_MFA_CODE,
    CONF_PROPERTY_ID,
    CONF_RESEND,
    CONF_UNIT_ID,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

_PASSWORD_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))

STEP_USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): str,
        vol.Required(CONF_PASSWORD): _PASSWORD_SELECTOR,
    }
)

STEP_MFA_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_MFA_CODE, default=""): str,
        vol.Optional(CONF_RESEND, default=False): bool,
    }
)

STEP_REAUTH_SCHEMA = vol.Schema({vol.Required(CONF_PASSWORD): _PASSWORD_SELECTOR})

# Sentinel returned by _login() when an MFA code has been emailed
_MFA = "mfa"


class NovaSolConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._username: str = ""
        self._password: str = ""
        self._client: NovaSolApiClient | None = None
        self._properties: list[dict] = []
        self._mfa_session: str = ""
        self._reauth_entry: ConfigEntry | None = None

    # ── Shared login helpers ──────────────────────────────────────────────────

    async def _login(self) -> str | None:
        """Password login. Returns None on success, _MFA if a code was emailed, else an error key."""
        self._client = NovaSolApiClient(
            async_get_clientsession(self.hass), self._username, self._password
        )
        try:
            await self._client.authenticate()
        except MfaRequired as exc:
            self._mfa_session = exc.session
            return _MFA
        except AuthError:
            return "invalid_auth"
        except aiohttp.ClientError:
            return "cannot_connect"
        except Exception:
            _LOGGER.exception("Unexpected error during Novasol login")
            return "unknown"
        return None

    async def _after_login(self) -> ConfigFlowResult:
        """Tokens are in self._client — finish either the re-auth or the initial setup."""
        tokens = self._client.dump_tokens()

        if self._reauth_entry is not None:
            entry = self._reauth_entry
            self.hass.config_entries.async_update_entry(
                entry,
                data={**entry.data, CONF_PASSWORD: self._password, **tokens},
            )
            await self.hass.config_entries.async_reload(entry.entry_id)
            return self.async_abort(reason="reauth_successful")

        try:
            self._properties = await self._client.get_properties()
        except aiohttp.ClientError:
            return self.async_abort(reason="cannot_connect")
        if not self._properties:
            return self.async_abort(reason="no_properties")
        if len(self._properties) == 1:
            return await self._create_entry(self._properties[0])
        return await self.async_step_select_property()

    # ── Steps ─────────────────────────────────────────────────────────────────

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            self._username = user_input[CONF_USERNAME]
            self._password = user_input[CONF_PASSWORD]
            result = await self._login()
            if result == _MFA:
                return await self.async_step_mfa()
            if result is None:
                return await self._after_login()
            errors["base"] = result

        return self.async_show_form(
            step_id="user",
            data_schema=STEP_USER_SCHEMA,
            errors=errors,
        )

    async def async_step_mfa(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the 8-digit code Novasol emailed."""
        errors: dict[str, str] = {}

        if user_input is not None:
            if user_input.get(CONF_RESEND):
                result = await self._login()
                if result is None:  # MFA no longer required — we're in
                    return await self._after_login()
                errors["base"] = "code_resent" if result == _MFA else result
            else:
                code = "".join(ch for ch in user_input.get(CONF_MFA_CODE, "") if ch.isdigit())
                if len(code) != 8:
                    errors["base"] = "invalid_code"
                else:
                    try:
                        await self._client.verify_mfa(code, self._mfa_session)
                    except MfaError as exc:
                        errors["base"] = exc.reason
                    except aiohttp.ClientError:
                        errors["base"] = "cannot_connect"
                    except Exception:
                        _LOGGER.exception("Unexpected error during Novasol MFA verification")
                        errors["base"] = "unknown"
                    else:
                        return await self._after_login()

        return self.async_show_form(
            step_id="mfa",
            data_schema=STEP_MFA_SCHEMA,
            errors=errors,
            description_placeholders={"email": self._username},
        )

    async def async_step_select_property(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            prop = next(
                p for p in self._properties
                if p["property_id"] == user_input[CONF_PROPERTY_ID]
            )
            return await self._create_entry(prop)

        options = {p["property_id"]: p["name"] for p in self._properties}
        return self.async_show_form(
            step_id="select_property",
            data_schema=vol.Schema({vol.Required(CONF_PROPERTY_ID): vol.In(options)}),
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Started by HA when setup or a poll raises ConfigEntryAuthFailed."""
        self._reauth_entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
        self._username = entry_data[CONF_USERNAME]
        self._password = entry_data.get(CONF_PASSWORD, "")
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm the password; only now is the MFA email triggered."""
        errors: dict[str, str] = {}

        if user_input is not None:
            self._password = user_input[CONF_PASSWORD]
            result = await self._login()
            if result == _MFA:
                return await self.async_step_mfa()
            if result is None:
                return await self._after_login()
            errors["base"] = result

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=self.add_suggested_values_to_schema(
                STEP_REAUTH_SCHEMA, {CONF_PASSWORD: self._password}
            ),
            errors=errors,
            description_placeholders={"email": self._username},
        )

    async def _create_entry(self, prop: dict) -> ConfigFlowResult:
        await self.async_set_unique_id(f"{DOMAIN}_{prop['property_id']}_{prop['unit_id']}")
        self._abort_if_unique_id_configured()

        return self.async_create_entry(
            title=f"Novasol {prop['property_id']}",
            data={
                CONF_USERNAME:    self._username,
                CONF_PASSWORD:    self._password,
                CONF_PROPERTY_ID: prop["property_id"],
                CONF_UNIT_ID:     prop["unit_id"],
                **self._client.dump_tokens(),
            },
        )
