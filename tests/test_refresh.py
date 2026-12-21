"""Regression tests for the PyroVeille refresh lifecycle."""

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.config_entries import current_entry

from custom_components.pyroveille.api import (
    GEOCODE_RETRY_DELAY,
    FeuxDeForetApiError,
    FeuxDeForetClient,
)
from custom_components.pyroveille.const import (
    CONF_CENTER_LATITUDE,
    CONF_CENTER_LONGITUDE,
    CONF_GEOCODE_MISSING_COORDINATES,
)
from custom_components.pyroveille.coordinator import FeuxDeForetDataCoordinator


class RefreshTests(unittest.IsolatedAsyncioTestCase):
    def make_coordinator(self, **options):
        hass = MagicMock()
        entry = MagicMock(
            data={CONF_CENTER_LATITUDE: 43.6, CONF_CENTER_LONGITUDE: 3.9},
            options=options,
        )
        with (
            patch("custom_components.pyroveille.coordinator.FeuxDeForetClient"),
            patch("homeassistant.helpers.frame.report_usage"),
            current_entry.set(entry),
        ):
            return FeuxDeForetDataCoordinator(hass, entry)

    async def test_optional_requests_start_after_first_refresh(self):
        coordinator = self.make_coordinator(**{CONF_GEOCODE_MISSING_COORDINATES: True})
        coordinator.client.async_get_recent_fires = AsyncMock(return_value=[])
        with (
            patch.object(coordinator, "_async_update_local_weather") as weather,
            patch.object(coordinator, "_async_update_fire_hotspots") as hotspots,
            patch.object(coordinator, "_async_update_aircraft_positions") as aircraft,
        ):
            self.assertEqual(await coordinator._async_update_data(), [])
            weather.assert_not_awaited()
            hotspots.assert_not_awaited()
            aircraft.assert_not_awaited()
            coordinator.client.async_get_recent_fires.assert_awaited_once()
            self.assertFalse(coordinator.client.async_get_recent_fires.call_args.kwargs["geocode_missing"])

            self.assertEqual(await coordinator._async_update_data(), [])
            self.assertTrue(coordinator.client.async_get_recent_fires.call_args.kwargs["geocode_missing"])
            weather.assert_awaited_once_with([])
            hotspots.assert_awaited_once_with([])
            aircraft.assert_awaited_once_with()

    async def test_aircraft_polls_do_not_overlap(self):
        coordinator = self.make_coordinator()
        coordinator.enable_aircraft_tracking = True
        started = asyncio.Event()
        finish = asyncio.Event()

        async def fetch():
            started.set()
            await finish.wait()

        with patch.object(coordinator, "_async_fetch_aircraft_positions", side_effect=fetch) as poll:
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(coordinator._async_update_aircraft_positions())
                await started.wait()
                try:
                    await asyncio.wait_for(coordinator._async_update_aircraft_positions(), timeout=1)
                    poll.assert_awaited_once()
                finally:
                    finish.set()


class FireFeedTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        with patch("custom_components.pyroveille.api.async_get_clientsession"):
            self.client = FeuxDeForetClient(
                MagicMock(), "https://example.test", geocode_missing=True
            )

    async def test_invalid_recent_feed_is_not_an_empty_update(self):
        response = self.client._session.get.return_value.__aenter__.return_value
        response.status = 200
        response.json.side_effect = ValueError("Invalid JSON")
        with self.assertRaises(FeuxDeForetApiError):
            await self.client.async_get_recent_fires()

        response.json.side_effect = None
        response.json.return_value = {"signalements": "invalid"}
        with self.assertRaises(FeuxDeForetApiError):
            await self.client.async_get_recent_fires()

    async def test_invalid_map_feed_is_optional(self):
        response = self.client._session.get.return_value.__aenter__.return_value
        response.status = 200
        response.json.side_effect = ValueError("Invalid JSON")
        with patch.object(self.client, "_request_json", return_value={"signalements": []}):
            self.assertEqual(await self.client.async_get_recent_fires(), [])

    async def test_failed_geocoding_is_retried_and_success_is_cached(self):
        alert = self.client._normalize_fire({"id": "test", "commune": "Uzès"})
        with (
            patch.object(self.client, "_async_geocode", side_effect=[None, (44.0, 4.4)]) as geocode,
            patch("custom_components.pyroveille.api.monotonic", return_value=100) as now,
        ):
            self.assertIs(await self.client._async_geocode_alert(alert), alert)
            self.assertIs(await self.client._async_geocode_alert(alert), alert)
            geocode.assert_awaited_once()

            now.return_value += GEOCODE_RETRY_DELAY
            resolved = await self.client._async_geocode_alert(alert)
            self.assertEqual((resolved.latitude, resolved.longitude), (44.0, 4.4))
            self.assertEqual(await self.client._async_geocode_alert(alert), resolved)
            self.assertEqual(geocode.await_count, 2)
