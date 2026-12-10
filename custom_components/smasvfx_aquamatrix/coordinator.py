"""DataUpdateCoordinator for AQUAmatrix SMASVFX."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import SMASVFXClient

UPDATE_INTERVAL = timedelta(hours=6)


class SMASVFXCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Class to manage fetching AQUAmatrix data."""

    def __init__(
        self, hass: HomeAssistant, client: SMASVFXClient, logger: logging.Logger | None = None
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            logger=logger or logging.getLogger(__name__),
            name="SMASVFX Coordinator",
            update_interval=UPDATE_INTERVAL,
        )
        self.client = client

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data from AQUAmatrix."""
        results: dict[str, Any] = {}
        errors: list[str] = []

        if not getattr(self.client, "_rvt", None):
            try:
                await self.client._refresh_page_token()
            except Exception:
                try:
                    login_res = await self.client.login()
                    if login_res == "mfa_required":
                        raise ConfigEntryAuthFailed(
                            "Two-factor authentication code required."
                        )
                except ConfigEntryAuthFailed:
                    raise
                except Exception as e:
                    errors.append(f"login: {e}")

        async def get_safe(key: str, coro: Any) -> None:
            """Safely fetch data and handle errors."""
            try:
                results[key] = await coro
            except Exception as e:
                errors.append(f"{key}: {e}")

        await get_safe("last_reading", self.client.get_last_reading())
        await get_safe("consumptions", self.client.get_consumptions_graph())
        await get_safe("billed", self.client.get_billed_graph())
        await get_safe("billing_info", self.client.get_billing_info())

        if results:
            self.logger.debug("SMASVFX update ok keys=%s errors=%s", list(results.keys()), errors)
            return results

        joined_errors = "; ".join(errors) if errors else "No data"
        if "MFA" in joined_errors or "Session not authenticated" in joined_errors:
            raise ConfigEntryAuthFailed(joined_errors)

        raise UpdateFailed(joined_errors)



