"""DataUpdateCoordinator for the DWD Enthalpie integration."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    DOMAIN,
    MAP_BASE_URL,
    MAP_FILENAMES,
    OFF_SEASON_MARKER,
    OFF_SEASON_UPDATE_INTERVAL_HOURS,
    SOURCE_URL,
    UPDATE_INTERVAL_MINUTES,
)
from .parser import StationForecast, parse_page

_LOGGER = logging.getLogger(__name__)

_IN_SEASON_INTERVAL = timedelta(minutes=UPDATE_INTERVAL_MINUTES)
_OFF_SEASON_INTERVAL = timedelta(hours=OFF_SEASON_UPDATE_INTERVAL_HOURS)


class DwdEnthalpieCoordinator(DataUpdateCoordinator[dict[str, StationForecast]]):
    """Fetches the DWD page once and serves all configured stations."""

    def __init__(self, hass: HomeAssistant) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=_IN_SEASON_INTERVAL,
        )
        self.last_fetch: datetime | None = None
        # True while the DWD publishes no enthalpy data (winter mode).
        self.off_season: bool = False
        # Cached PNG bytes for the 5 Germany-wide forecast maps (index = day offset).
        # None until first successful fetch; stale bytes kept on subsequent failures.
        self.map_images: list[bytes | None] = [None] * len(MAP_FILENAMES)

    async def _async_update_data(self) -> dict[str, StationForecast]:
        session = async_get_clientsession(self.hass)

        try:
            html = await self._fetch_html(session)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise UpdateFailed(f"Error fetching DWD page: {err}") from err

        # Parsing is CPU-bound (~50 KB page). Run it in the executor to keep
        # the event loop responsive even on small devices.
        result = await self.hass.async_add_executor_job(parse_page, html)

        has_marker = OFF_SEASON_MARKER in html.lower()
        self._set_off_season(has_marker or not result, has_marker)

        # The map PNGs only exist during the season; outside it they 404.
        if not self.off_season:
            await self._fetch_maps(session)

        self.last_fetch = datetime.now(timezone.utc)
        return result

    def _set_off_season(self, off_season: bool, has_marker: bool) -> None:
        """Switch winter mode on/off, logging only on transitions."""
        if off_season and not self.off_season:
            if has_marker:
                _LOGGER.info(
                    "DWD publishes no enthalpy data outside the season — winter mode "
                    "on (checking every %d h, maps paused)",
                    OFF_SEASON_UPDATE_INTERVAL_HOURS,
                )
            else:
                _LOGGER.warning(
                    "DWD enthalpy page contained no station data and no off-season "
                    "notice — the page layout may have changed. Treating as off-season"
                )
            self.map_images = [None] * len(MAP_FILENAMES)
            self.update_interval = _OFF_SEASON_INTERVAL
        elif not off_season and self.off_season:
            _LOGGER.info("DWD enthalpy season started — winter mode off")
            self.update_interval = _IN_SEASON_INTERVAL
        self.off_season = off_season

    async def _fetch_html(self, session: aiohttp.ClientSession) -> str:
        async with session.get(
            SOURCE_URL, timeout=aiohttp.ClientTimeout(total=30)
        ) as resp:
            resp.raise_for_status()
            return await resp.text()

    async def _fetch_maps(self, session: aiohttp.ClientSession) -> None:
        """Fetch all 5 forecast map PNGs in parallel (non-critical)."""

        async def _fetch_one(index: int, filename: str) -> None:
            url = MAP_BASE_URL + filename
            try:
                async with session.get(
                    url, timeout=aiohttp.ClientTimeout(total=30)
                ) as resp:
                    resp.raise_for_status()
                    self.map_images[index] = await resp.read()
            except (aiohttp.ClientError, TimeoutError) as err:
                _LOGGER.warning("Failed to fetch DWD map %s: %s", filename, err)

        await asyncio.gather(*[
            _fetch_one(i, f) for i, f in enumerate(MAP_FILENAMES)
        ])
