from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry, ConfigFlowResult
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import SMASVFXClient
from .const import CONF_TENANT, DOMAIN

_LOGGER = logging.getLogger(__name__)


class SMASVFXConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for AQUAmatrix SMASVFX."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the config flow."""
        self.client: SMASVFXClient | None = None
        self.data: dict[str, Any] = {}
        self._reauth_entry: ConfigEntry | None = None

    async def _try_login(
        self, tenant: str, username: str, password: str
    ) -> tuple[bool | str, dict[str, str]]:
        """Create client, store pending data, and attempt login."""
        errors: dict[str, str] = {}
        clean_tenant = tenant.strip("/")
        base_url = f"https://www.aquamatrix.pt/{clean_tenant}"
        self.data = {
            CONF_TENANT: clean_tenant,
            CONF_USERNAME: username,
            CONF_PASSWORD: password,
        }

        session = async_get_clientsession(self.hass)
        self.client = SMASVFXClient(
            base_url=base_url,
            session=session,
            tenant=clean_tenant,
            username=username,
            password=password,
            logger=_LOGGER,
        )

        try:
            result = await self.client.login()
        except Exception as err:
            _LOGGER.exception("Authentication request failed: %s", err)
            errors["base"] = "cannot_connect"
            return False, errors

        if result == "mfa_required":
            return "mfa_required", errors
        if not result:
            errors["base"] = "invalid_auth"
            return False, errors

        return True, errors

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step of the config flow."""
        errors: dict[str, str] = {}
        self._reauth_entry = None

        if user_input is not None:
            status, errors = await self._try_login(
                tenant=user_input[CONF_TENANT],
                username=user_input[CONF_USERNAME],
                password=user_input[CONF_PASSWORD],
            )
            if status == "mfa_required":
                return await self.async_step_mfa()
            if status is True:
                tenant = self.data[CONF_TENANT]
                username = self.data[CONF_USERNAME]
                await self.async_set_unique_id(f"{tenant}:{username}")
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=f"AQUAmatrix ({tenant})",
                    data=self.data,
                )

        schema = vol.Schema(
            {
                vol.Required(CONF_TENANT, default="SMASVFX"): str,
                vol.Required(CONF_USERNAME): str,
                vol.Required(CONF_PASSWORD): str,
            }
        )
        return self.async_show_form(
            step_id="user",
            data_schema=schema,
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start re-authentication for an existing config entry."""
        self._reauth_entry = self._get_reauth_entry()
        self.data = {
            CONF_TENANT: str(entry_data.get(CONF_TENANT) or "SMASVFX").strip("/"),
            CONF_USERNAME: str(entry_data.get(CONF_USERNAME) or ""),
            CONF_PASSWORD: "",
        }
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm credentials during re-authentication."""
        errors: dict[str, str] = {}

        if user_input is not None:
            tenant = str(self.data.get(CONF_TENANT) or "SMASVFX").strip("/")
            status, errors = await self._try_login(
                tenant=tenant,
                username=user_input[CONF_USERNAME],
                password=user_input[CONF_PASSWORD],
            )
            if status == "mfa_required":
                return await self.async_step_mfa()
            if status is True:
                reauth_entry = self._reauth_entry or self._get_reauth_entry()
                return self.async_update_reload_and_abort(
                    reauth_entry,
                    data=self.data,
                )

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_USERNAME,
                    default=self.data.get(CONF_USERNAME, ""),
                ): str,
                vol.Required(CONF_PASSWORD): str,
            }
        )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=schema,
            errors=errors,
        )

    async def async_step_mfa(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the MFA verification code step for both user and reauth flows."""
        errors: dict[str, str] = {}

        if user_input is not None:
            assert self.client is not None
            code = user_input["verification_code"]
            try:
                success = await self.client.verify_mfa(code)
                if success:
                    tenant = str(self.data.get(CONF_TENANT) or "SMASVFX").strip("/")
                    username = str(self.data.get(CONF_USERNAME) or "")

                    if self._reauth_entry is not None:
                        return self.async_update_reload_and_abort(
                            self._reauth_entry,
                            data=self.data,
                        )

                    await self.async_set_unique_id(f"{tenant}:{username}")
                    self._abort_if_unique_id_configured()
                    return self.async_create_entry(
                        title=f"AQUAmatrix ({tenant})",
                        data=self.data,
                    )
                errors["base"] = "invalid_mfa_code"
            except Exception as err:
                _LOGGER.exception("MFA verification failed: %s", err)
                errors["base"] = "invalid_mfa_code"

        schema = vol.Schema(
            {
                vol.Required("verification_code"): str,
            }
        )
        return self.async_show_form(
            step_id="mfa",
            data_schema=schema,
            errors=errors,
        )
        
