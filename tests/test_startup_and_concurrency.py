from __future__ import annotations

import asyncio
import datetime
import importlib
import os
import sys
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)


_MOCKED_MODULES: list[str] = []


def _install_stubs_if_needed() -> None:
    """Install lightweight stubs only when homeassistant/deps are absent locally."""
    try:
        import homeassistant  # noqa: F401
        import dateutil  # noqa: F401
        import curl_cffi  # noqa: F401
        return
    except ImportError:
        pass

    def _ensure_mod(name: str, attrs: dict | None = None) -> types.ModuleType:
        if name not in sys.modules:
            mod = types.ModuleType(name)
            sys.modules[name] = mod
            _MOCKED_MODULES.append(name)
        else:
            mod = sys.modules[name]
        if attrs:
            for k, v in attrs.items():
                setattr(mod, k, v)
        return mod

    class _DummySensorEntity:
        _attr_native_value = None
        entity_id = "sensor.clp"
        hass = None

        async def async_added_to_hass(self) -> None:
            return None

        async def async_will_remove_from_hass(self) -> None:
            return None

        async def async_update_ha_state(self, force_refresh: bool = False) -> None:
            if force_refresh and hasattr(self, "async_update"):
                await self.async_update()

        def async_write_ha_state(self) -> None:
            return None

    class _DummyEnum:
        def __init__(self, **kw):
            for k, v in kw.items():
                setattr(self, k, v)

    _ensure_mod("curl_cffi")
    _ensure_mod("curl_cffi.requests", {"AsyncSession": MagicMock})
    _ensure_mod("dateutil")
    _ensure_mod(
        "dateutil.relativedelta",
        {"relativedelta": lambda **kw: datetime.timedelta(days=30 * kw.get("months", 0))},
    )

    class _ConfigEntryAuthFailed(Exception):
        pass

    _ensure_mod("homeassistant")
    _ensure_mod("homeassistant.core", {"HomeAssistant": object})
    _ensure_mod("homeassistant.exceptions", {"ConfigEntryAuthFailed": _ConfigEntryAuthFailed})
    _ensure_mod("homeassistant.config_entries", {"ConfigEntry": object})
    _ensure_mod(
        "homeassistant.const",
        {
            "CONF_NAME": "name",
            "CONF_TIMEOUT": "timeout",
            "CONF_TYPE": "type",
            "EntityCategory": _DummyEnum(DIAGNOSTIC="diagnostic"),
            "UnitOfEnergy": _DummyEnum(KILO_WATT_HOUR="kWh"),
        },
    )
    _ensure_mod(
        "homeassistant.components.sensor",
        {
            "SensorDeviceClass": _DummyEnum(MONETARY="monetary", ENERGY="energy"),
            "SensorEntity": _DummySensorEntity,
            "SensorStateClass": _DummyEnum(MEASUREMENT="measurement", TOTAL="total"),
        },
    )
    _ensure_mod("homeassistant.components")
    _ensure_mod("homeassistant.components.recorder", {"get_instance": MagicMock()})
    _ensure_mod(
        "homeassistant.components.recorder.models",
        {
            "StatisticData": dict,
            "StatisticMetaData": dict,
            "StatisticMeanType": _DummyEnum(NONE="none"),
        },
    )
    _ensure_mod(
        "homeassistant.components.recorder.statistics",
        {"async_add_external_statistics": MagicMock(), "get_last_statistics": MagicMock()},
    )
    _ensure_mod("homeassistant.helpers")
    _ensure_mod("homeassistant.helpers.device_registry", {"DeviceInfo": dict, "async_get": MagicMock(), "async_entries_for_config_entry": MagicMock(return_value=[])})
    _ensure_mod("homeassistant.helpers.entity_registry", {"async_get": MagicMock(), "async_entries_for_device": MagicMock(return_value=[])})
    _ensure_mod("homeassistant.helpers.entity_platform", {"AddEntitiesCallback": object})
    _ensure_mod("homeassistant.helpers.typing", {"ConfigType": dict, "DiscoveryInfoType": dict})

    def _passthrough_throttle(_delta):
        def _dec(fn):
            return fn
        return _dec

    _ensure_mod("homeassistant.util", {"Throttle": _passthrough_throttle})

    if not hasattr(asyncio, "timeout"):
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def _dummy_timeout(_secs):
            yield

        asyncio.timeout = _dummy_timeout  # type: ignore[attr-defined]


_install_stubs_if_needed()
init_mod = importlib.import_module("custom_components.clphk")
sensor_mod = importlib.import_module("custom_components.clphk.sensor")
from homeassistant.exceptions import ConfigEntryAuthFailed  # noqa: E402


def tearDownModule() -> None:  # noqa: N802
    for name in reversed(_MOCKED_MODULES):
        sys.modules.pop(name, None)


class TestStartupAndConcurrency(unittest.IsolatedAsyncioTestCase):
    def _make_hass_and_entry(self):
        entry = MagicMock()
        entry.entry_id = "test_entry_123"
        created_bg_tasks = []

        def _entry_bg_task(hass, coro, name, eager_start=True):
            task = asyncio.create_task(coro)
            created_bg_tasks.append((name, task))
            return task

        entry.async_create_background_task = MagicMock(side_effect=_entry_bg_task)

        hass = MagicMock()
        hass.data = {
            sensor_mod.DOMAIN: {
                "test_entry_123": {
                    "access_token": "acc-token",
                    "refresh_token": "ref-token",
                    "token_lock": asyncio.Lock(),
                    "sensors": [],
                }
            }
        }
        hass.config_entries.async_get_entry = MagicMock(return_value=entry)
        hass.async_create_background_task = MagicMock(
            side_effect=lambda coro, name, eager_start=True: asyncio.create_task(coro)
        )
        return hass, entry, created_bg_tasks

    async def test_setup_platform_is_non_blocking(self):
        hass, _, _ = self._make_hass_and_entry()
        recorded_calls = []

        def _fake_add_entities(entities, update_before_add=False):
            recorded_calls.append((list(entities), update_before_add))

        await sensor_mod.async_setup_platform(
            hass,
            {},
            _fake_add_entities,
            discovery_info={
                "entry_id": "test_entry_123",
                "name": "CLP",
                "access_token": "acc-token",
                "refresh_token": "ref-token",
                "renewable_energy_sensor_enable": True,
            },
        )

        self.assertEqual(len(recorded_calls), 1)
        entities, update_before_add = recorded_calls[0]
        # Must NEVER block HA startup with update_before_add=True
        self.assertFalse(update_before_add)
        # 1 main + 10 sub-sensors + 1 renewable = 12 entities
        self.assertEqual(len(entities), 12)

    async def test_contract_account_selection(self):
        hass, _, _ = self._make_hass_and_entry()
        accounts = [
            {"caNo": "001", "status": "INACTIVE"},
            {"caNo": "002", "status": "ACTIVE"},
            {"caNo": "003", "status": "ACTIVE"},
        ]
        for ca_number, expected in ((None, "002"), ("003", "003"), ("999", None)):
            with self.subTest(ca_number=ca_number):
                add_entities = MagicMock()
                await sensor_mod.async_setup_platform(
                    hass,
                    {},
                    add_entities,
                    discovery_info={
                        "entry_id": "test_entry_123",
                        "ca_number": ca_number,
                        "renewable_energy_sensor_enable": True,
                    },
                )
                entities = add_entities.call_args.args[0]
                for sensor in (entities[0], entities[-1]):
                    sensor.api_request = AsyncMock(return_value={"data": accounts})
                    if expected is None:
                        sensor.async_fetch_monthly_tariff = AsyncMock()
                        with self.assertLogs(sensor_mod.__name__, level="ERROR"):
                            await sensor.async_update()
                        self.assertIsNone(sensor._account)
                        self.assertEqual(sensor.api_request.await_count, 1)
                    else:
                        await sensor.main_get_account_detail()
                    self.assertEqual(sensor._account_number, expected)

    async def test_added_to_hass_schedules_background_task_and_cancel_on_remove(self):
        hass, entry, created_bg_tasks = self._make_hass_and_entry()
        sensor = sensor_mod.CLPSensor(
            hass=hass,
            sensor_type="main",
            name="CLP",
            timeout=30,
            entry_id="test_entry_123",
        )
        sensor.entity_id = "sensor.clp"

        started = asyncio.Event()
        gate = asyncio.Event()

        async def _slow_update(force_refresh=False):
            started.set()
            await gate.wait()

        with patch.object(sensor, "async_update_ha_state", side_effect=_slow_update):
            # async_added_to_hass must return immediately without awaiting _slow_update
            await asyncio.wait_for(sensor.async_added_to_hass(), timeout=0.2)
            self.assertEqual(len(created_bg_tasks), 1)
            self.assertEqual(created_bg_tasks[0][0], "clphk_initial_update_main")
            entry.async_create_background_task.assert_called_once()

            # Allow background task to start after asyncio.sleep(0)
            await asyncio.wait_for(started.wait(), timeout=0.5)

            # Removing the entity cancels the pending background task cleanly
            await sensor.async_will_remove_from_hass()
            await asyncio.sleep(0)
            self.assertTrue(created_bg_tasks[0][1].cancelled())

    async def test_fetch_all_concurrent_and_hourly_interval_respected(self):
        hass, _, _ = self._make_hass_and_entry()
        sensor = sensor_mod.CLPSensor(
            hass=hass,
            sensor_type="main",
            name="CLP",
            timeout=30,
            get_acct=True,
            get_bill=True,
            get_estimation=True,
            get_bimonthly=True,
            get_daily=True,
            get_hourly=True,
            get_hourly_days=2,
            entry_id="test_entry_123",
        )
        sensor._daily_totals = {"20261204": 5.0}

        async def _fake_tariff():
            await asyncio.sleep(0.05)
            now = datetime.datetime.now(sensor._timezone)
            sensor._latest_tariff = {"year_month": (now.year, now.month), "tier_rates": [0.945], "tier_limits": []}
            sensor._tariff_last_fetch_time = now
            return sensor._latest_tariff

        async def _fake_acct():
            await asyncio.sleep(0.05)
            sensor._account_number = "123456789"
            sensor._account_last_fetch_time = datetime.datetime.now(sensor._timezone)

        async def _fake_bill():
            await asyncio.sleep(0.05)
            sensor._bills = {"bill": [], "payment": []}
            sensor._bill_last_fetch_time = datetime.datetime.now(sensor._timezone)

        async def _fake_est():
            await asyncio.sleep(0.05)
            sensor._estimation = {"current_consumption": 100.0}
            sensor._estimation_last_fetch_time = datetime.datetime.now(sensor._timezone)

        async def _fake_bim():
            await asyncio.sleep(0.05)
            sensor._bimonthly = []
            sensor._bimonthly_last_fetch_time = datetime.datetime.now(sensor._timezone)

        async def _fake_daily():
            await asyncio.sleep(0.05)
            sensor._daily = []
            sensor._daily_last_fetch_time = datetime.datetime.now(sensor._timezone)

        hourly_calls = 0

        async def _fake_api_request(**kwargs):
            nonlocal hourly_calls
            hourly_calls += 1
            await asyncio.sleep(0.05)
            return {"data": {"results": [{"startDate": "20261205010000", "expireDate": "20261205020000", "kwhTotal": "0.5"}]}}

        with (
            patch.object(sensor, "async_fetch_monthly_tariff", side_effect=_fake_tariff),
            patch.object(sensor, "main_get_account_detail", side_effect=_fake_acct),
            patch.object(sensor, "main_get_bill", side_effect=_fake_bill),
            patch.object(sensor, "main_get_estimation", side_effect=_fake_est),
            patch.object(sensor, "main_get_bimonthly", side_effect=_fake_bim),
            patch.object(sensor, "main_get_daily", side_effect=_fake_daily),
            patch.object(sensor, "api_request", side_effect=_fake_api_request),
            patch.object(sensor, "_import_hourly_statistics", new=AsyncMock()),
        ):
            t0 = asyncio.get_running_loop().time()
            await sensor._fetch_all()
            elapsed = asyncio.get_running_loop().time() - t0

            # 7 requests * 0.05s = 0.35s sequentially, vs 4 parallel stages (~0.20s)
            self.assertLess(elapsed, 0.30)
            self.assertEqual(hourly_calls, 2)
            self.assertIsNotNone(sensor._hourly_last_fetch_time)

            # Second _fetch_all within HOURLY_TASK_INTERVAL must NOT re-poll hourly!
            hourly_calls = 0
            await sensor._fetch_all()
            self.assertEqual(hourly_calls, 0)

    async def test_main_get_daily_propagates_fatal_auth_error(self):
        hass, _, _ = self._make_hass_and_entry()
        sensor = sensor_mod.CLPSensor(
            hass=hass,
            sensor_type="main",
            name="CLP",
            timeout=30,
            entry_id="test_entry_123",
        )
        sensor._account_number = "123456789"

        with patch.object(
            sensor,
            "api_request",
            side_effect=sensor_mod.FatalAuthError("expired"),
        ):
            with self.assertRaises(sensor_mod.FatalAuthError):
                await sensor.main_get_daily()

    async def test_unique_id_stays_stable_when_display_name_changes(self):
        hass, _, _ = self._make_hass_and_entry()
        sensor = sensor_mod.CLPSensor(
            hass=hass,
            sensor_type="main",
            name="My Home CLP",
            unique_id_name="CLP",
            timeout=30,
            entry_id="test_entry_123",
        )
        self.assertEqual(sensor.name, "My Home CLP")
        self.assertEqual(sensor.unique_id, "clphk_main_clp")

    async def test_async_update_notifies_sub_sensors_on_fatal_auth_error(self):
        hass, _, _ = self._make_hass_and_entry()
        sensor = sensor_mod.CLPSensor(
            hass=hass,
            sensor_type="main",
            name="CLP",
            timeout=30,
            entry_id="test_entry_123",
        )
        sub = MagicMock()
        sub.hass = hass
        sensor.register_sub_sensor(sub)

        with patch.object(sensor, "_fetch_all", side_effect=sensor_mod.FatalAuthError("dead")):
            await sensor.async_update()

        self.assertTrue(sensor._fatal_error)
        sub.async_write_ha_state.assert_called_once()

    async def test_tariff_fallback_retries_after_cooldown(self):
        hass, _, _ = self._make_hass_and_entry()
        sensor = sensor_mod.CLPSensor(
            hass=hass,
            sensor_type="main",
            name="CLP",
            timeout=30,
            entry_id="test_entry_123",
        )
        now = datetime.datetime.now(sensor._timezone)
        sensor._latest_tariff = {
            "year_month": (now.year, now.month),
            "fuel_cents": 47.4,
            "tier_rates": [0.945],
            "tier_limits": [],
            "last_synced": None,
        }
        # Older than 1 hour -> should NOT short-circuit and MUST attempt API sync
        sensor._tariff_last_fetch_time = now - datetime.timedelta(hours=2)

        called = False

        class _FakeSession:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, *args, **kwargs):
                nonlocal called
                called = True
                resp = MagicMock()
                resp.status_code = 200
                resp.json.return_value = {
                    "results": [
                        {"ChargeType": "Energy charge", "Rate": 0.95, "Consumption": 400},
                        {"ChargeType": "Fuel cost adjustment", "Rate": 0.48},
                    ]
                }
                return resp

        with patch.object(sensor_mod, "AsyncSession", return_value=_FakeSession()):
            res = await sensor.async_fetch_monthly_tariff()

        self.assertTrue(called)
        self.assertIsNotNone(res.get("last_synced"))
        self.assertEqual(res.get("fuel_cents"), 48.0)

    def test_safe_add_external_statistics_handles_missing_recorder(self):
        hass, _, _ = self._make_hass_and_entry()
        sensor = sensor_mod.CLPSensor(
            hass=hass,
            sensor_type="main",
            name="CLP",
            timeout=30,
            entry_id="test_entry_123",
        )
        with patch.object(sensor_mod, "async_add_external_statistics", side_effect=KeyError("recorder")):
            sensor._safe_add_external_statistics({}, [])

    async def test_api_request_refreshes_on_401_and_recovers(self):
        hass, entry, _ = self._make_hass_and_entry()
        hass.services.async_call = AsyncMock()
        sensor = sensor_mod.CLPSensor(
            hass=hass,
            sensor_type="main",
            name="CLP",
            timeout=30,
            entry_id="test_entry_123",
        )

        responses = [
            MagicMock(status_code=401, text='{"code": 401, "message": "unauthorized"}'),
            # Refresh immediate attempt 1 fails with 500, attempt 2 succeeds with 200
            MagicMock(status_code=500, text="temporary glitch"),
            MagicMock(status_code=200, text='{"data":{"access_token":"new-acc","refresh_token":"new-ref","expires_in":3600}}'),
            # Retried data request succeeds
            MagicMock(status_code=200, text='{"data":{"ok":true}}', json=lambda: {"data": {"ok": True}}),
        ]

        class _FakeSeqSession:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def request(self, *args, **kwargs):
                return responses.pop(0)

        with (
            patch.object(sensor_mod, "AsyncSession", side_effect=lambda: _FakeSeqSession()),
            patch.object(sensor_mod, "REFRESH_RETRY_DELAY_SECONDS", 0.0),
        ):
            data = await sensor.api_request(
                method="GET",
                url="https://api.clp.com.hk/ts1/ms/consumption/info",
                headers={"Authorization": "acc-token"},
            )

        self.assertEqual(data, {"data": {"ok": True}})
        self.assertEqual(sensor._access_token, "new-acc")
        self.assertEqual(sensor._refresh_token, "new-ref")
        self.assertEqual(hass.data[sensor_mod.DOMAIN]["test_entry_123"]["auth_fail_count"], 0)
        entry.async_start_reauth.assert_not_called()

    async def test_refresh_retries_across_cycles_before_fatal_reauth(self):
        hass, entry, _ = self._make_hass_and_entry()
        entry.title = "CLP"
        entry.data = {"access_token": "acc-token", "refresh_token": "ref-token"}
        entry.async_start_reauth = MagicMock()
        hass.services.async_call = AsyncMock()
        sensor = sensor_mod.CLPSensor(
            hass=hass,
            sensor_type="main",
            name="CLP",
            timeout=30,
            entry_id="test_entry_123",
        )

        class _Always401Session:
            def __init__(self):
                self.calls = 0

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def request(self, *args, **kwargs):
                self.calls += 1
                return MagicMock(status_code=401, text='{"message":"expired"}')

        sess = _Always401Session()

        with (
            patch.object(sensor_mod, "AsyncSession", side_effect=lambda: sess),
            patch.object(sensor_mod, "REFRESH_RETRY_DELAY_SECONDS", 0.0),
        ):
            # Cycle 1: 2 immediate attempts fail -> preserves tokens and raises RetryableAuthError
            with self.assertRaises(sensor_mod.RetryableAuthError):
                await sensor._refresh_access_token()

            self.assertEqual(sess.calls, 2)
            self.assertEqual(sensor._access_token, "acc-token")
            self.assertEqual(sensor._refresh_token, "ref-token")
            self.assertFalse(sensor._fatal_error)
            entry.async_start_reauth.assert_not_called()

            # Same cycle (within cooldown): concurrent caller skips duplicate HTTP hits
            with self.assertRaises(sensor_mod.RetryableAuthError):
                await sensor._refresh_access_token()
            self.assertEqual(sess.calls, 2)

            # Simulate next polling cycle (cooldown elapsed)
            hass.data[sensor_mod.DOMAIN]["test_entry_123"]["last_auth_fail_ts"] -= 120.0

            # Cycle 2: 2 more immediate attempts fail -> clears tokens, notifies, triggers native reauth
            with self.assertRaises(sensor_mod.FatalAuthError):
                await sensor._refresh_access_token()

        self.assertEqual(sess.calls, 4)
        self.assertTrue(sensor._fatal_error)
        self.assertIsNone(sensor._access_token)
        self.assertIsNone(sensor._refresh_token)
        entry.async_start_reauth.assert_called_once_with(hass)
        hass.services.async_call.assert_awaited()

    async def test_setup_entry_raises_auth_failed_when_tokens_missing(self):
        hass = MagicMock()
        hass.data = {}
        hass.services.async_call = AsyncMock()
        entry = MagicMock()
        entry.entry_id = "entry_missing_tok"
        entry.title = "CLP"
        entry.data = {"access_token": "", "refresh_token": ""}

        with self.assertRaises(ConfigEntryAuthFailed):
            await init_mod.async_setup_entry(hass, entry)

        hass.services.async_call.assert_awaited_once()
        call_args = hass.services.async_call.call_args[0]
        self.assertEqual(call_args[0], "persistent_notification")
        self.assertEqual(call_args[1], "create")

    def test_reauth_notification_language_matching_and_english_fallback(self):
        const_mod = importlib.import_module("custom_components.clphk.const")
        self.assertEqual(const_mod.resolve_language("zh-Hans"), "zh-Hans")
        self.assertEqual(const_mod.resolve_language("zh-CN"), "zh-Hans")
        self.assertEqual(const_mod.resolve_language("zh-SG"), "zh-Hans")
        self.assertEqual(const_mod.resolve_language("zh-Hant"), "zh-Hant")
        self.assertEqual(const_mod.resolve_language("zh-HK"), "zh-Hant")
        self.assertEqual(const_mod.resolve_language("zh-TW"), "zh-Hant")
        self.assertEqual(const_mod.resolve_language("en"), "en")
        self.assertEqual(const_mod.resolve_language("en-GB"), "en")
        self.assertEqual(const_mod.resolve_language("ja"), "en")
        self.assertEqual(const_mod.resolve_language(None), "en")

        t_en, m_en = const_mod.get_reauth_notification("fr", "CLP")
        self.assertIn("Authentication Required", t_en)
        self.assertIn("copy(JSON.stringify(", m_en)

        t_hant, m_hant = const_mod.get_reauth_notification("zh-HK", "CLP")
        self.assertIn("需要重新登入驗證", t_hant)
        self.assertIn("copy(JSON.stringify(", m_hant)

        t_hans, m_hans = const_mod.get_reauth_notification("zh-CN", "CLP")
        self.assertIn("需要重新登录验证", t_hans)
        self.assertIn("copy(JSON.stringify(", m_hans)


if __name__ == "__main__":
    unittest.main()
