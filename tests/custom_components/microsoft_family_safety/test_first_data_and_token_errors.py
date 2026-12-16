"""A kids-safety review of the fast startup: three fixes.

1. A service call made while there is no data waits for the first poll only
   while that poll can still bring the data. Once a poll has failed and none
   is running, the call is refused at once (nothing sent), not after 120 s.
2. Only a 400/401 ``invalid_grant`` from Microsoft's token endpoint means the
   sign-in is gone. A 5xx, a timeout or a garbled answer fails the poll, which
   is tried again; it does not start a reauthentication (which would stop
   polling, and refuse new locks, until a parent signs in again).
3. "First data in" means the coordinator has stored the data: a waiter never
   wakes to an empty coordinator while the rotated token is still being saved.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import UpdateFailed

import custom_components.microsoft_family_safety as integration
from custom_components.microsoft_family_safety import _pyfamilysafety_compat as compat
from custom_components.microsoft_family_safety import coordinator as coordinator_module
from custom_components.microsoft_family_safety.const import DOMAIN
from custom_components.microsoft_family_safety.coordinator import (
    FamilySafetyDataUpdateCoordinator,
)

from .test_fast_startup import (  # noqa: F401
    _Microsoft,
    _set_up,
    _settle,
    entry,
    platforms_off,
    writes,
)
from .test_no_web_session import CHILD, _fake_family_safety, transport  # noqa: F401

LOCK = {"account_id": str(CHILD), "platform": "Windows", "duration_hours": 1}


def _reauth_flows(hass, entry) -> list:
    return list(entry.async_get_active_flows(hass, {SOURCE_REAUTH}))


def _coordinator(hass) -> FamilySafetyDataUpdateCoordinator:
    entry = MockConfigEntry(domain=DOMAIN, data={"refresh_token": "rt"}, options={})
    entry.add_to_hass(hass)
    return FamilySafetyDataUpdateCoordinator(hass, entry)


# --- 1. no 120 s wait once the poll has failed ------------------------------------
async def test_call_after_a_failed_first_poll_is_refused_at_once(
    hass, entry, transport, writes, platforms_off, monkeypatch
):
    """The full FIRST_DATA_WAIT stays in force, yet the call answers at once."""
    assert integration.FIRST_DATA_WAIT >= 60
    # A retry is pending (long wait), no poll is running.
    monkeypatch.setattr(coordinator_module, "_FIRST_REFRESH_RETRIES", (3600,))
    side = _Microsoft(error=coordinator_module.HttpException("Network unreachable"))
    side.answer()
    with patch.object(coordinator_module.FamilySafety, "create", side.create):
        coordinator = await _set_up(hass, entry, side)
        for _ in range(20):
            await asyncio.sleep(0)
        assert side.calls == 1
        assert not coordinator.has_first_data

        with pytest.raises(HomeAssistantError, match="nothing was changed"):
            await asyncio.wait_for(
                hass.services.async_call(DOMAIN, "lock_platform", LOCK, blocking=True),
                1,
            )
    assert writes == []


async def test_call_waiting_on_the_first_poll_ends_when_it_fails(
    hass, entry, transport, writes, platforms_off, monkeypatch
):
    """A call made while the first poll runs waits; its failure ends the wait."""
    monkeypatch.setattr(coordinator_module, "_FIRST_REFRESH_RETRIES", (3600,))
    side = _Microsoft(error=coordinator_module.HttpException("Network unreachable"))
    with patch.object(coordinator_module.FamilySafety, "create", side.create):
        coordinator = await _set_up(hass, entry, side)
        call = hass.async_create_task(
            hass.services.async_call(DOMAIN, "lock_platform", LOCK, blocking=True)
        )
        for _ in range(20):
            await asyncio.sleep(0)
        # The poll is still running: the call waits for it.
        assert not call.done()

        side.answer()
        with pytest.raises(HomeAssistantError, match="nothing was changed"):
            await asyncio.wait_for(call, 1)
        assert not coordinator.has_first_data
    assert writes == []


async def test_call_waits_again_while_a_retry_runs(hass, transport):
    """A retry in flight brings the wait back; its data lets the call through."""
    coordinator = _coordinator(hass)
    await coordinator.async_load_saved_screentime()
    gate = asyncio.Event()
    family = _fake_family_safety("rt")

    async def create(**kwargs):
        if not gate.is_set():
            raise coordinator_module.HttpException("Network unreachable")
        return family

    async def held_create(**kwargs):
        await gate.wait()
        return family

    with patch.object(coordinator_module.FamilySafety, "create", create):
        await coordinator.async_refresh()
    assert not coordinator.has_first_data
    assert await coordinator.async_wait_first_data(120) is False

    with patch.object(coordinator_module.FamilySafety, "create", held_create):
        retry = hass.async_create_task(coordinator.async_refresh())
        await asyncio.sleep(0)
        waiter = hass.async_create_task(coordinator.async_wait_first_data(120))
        for _ in range(5):
            await asyncio.sleep(0)
        assert not waiter.done()
        gate.set()
        await retry
        assert await asyncio.wait_for(waiter, 1) is True
    assert coordinator.has_first_data


# --- 2. a Microsoft outage is not a refused sign-in --------------------------------
def _authenticator(answer: dict | Exception) -> SimpleNamespace:
    if isinstance(answer, Exception):
        handler = AsyncMock(side_effect=answer)
    else:
        handler = AsyncMock(return_value=answer)
    return SimpleNamespace(
        _login_lock=asyncio.Lock(),
        refresh_token="rt",
        _access_token="old",
        expires=datetime.now() - timedelta(minutes=1),
        user_id=None,
        _request_handler=handler,
    )


@pytest.mark.parametrize(
    "answer",
    [
        {"status": 503, "json": {}},
        {"status": 500, "json": {"error": "server_error"}},
        {"status": 429, "json": {"error": "temporarily_unavailable"}},
        {"status": 502, "json": {}, "text": "<html>Bad Gateway</html>"},
        {"status": 200, "json": {"access_token": "a"}},
        {"status": 200, "json": {"access_token": "a", "refresh_token": "r", "expires_in": "x"}},
        asyncio.TimeoutError(),
    ],
    ids=["503", "500", "429", "502-html", "incomplete", "bad-expiry", "timeout"],
)
async def test_token_endpoint_trouble_is_transient(answer):
    authenticator = _authenticator(answer)
    with pytest.raises(compat.TokenRefreshUnavailable) as raised:
        await compat._patched_perform_refresh(authenticator)
    # Other callers read errors by their text: no auth words in it.
    text = str(raised.value).lower()
    assert "auth" not in text and "token" not in text and "401" not in text
    assert authenticator.refresh_token == "rt"


@pytest.mark.parametrize("status", [400, 401])
async def test_invalid_grant_is_a_refused_sign_in(status):
    authenticator = _authenticator({"status": status, "json": {"error": "invalid_grant"}})
    with pytest.raises(compat.HttpException) as raised:
        await compat._patched_perform_refresh(authenticator)
    assert not isinstance(raised.value, compat.TokenRefreshUnavailable)
    assert "authentication failed" in str(raised.value)


async def test_a_good_refresh_still_works():
    authenticator = _authenticator({
        "status": 200,
        "json": {"access_token": "new", "refresh_token": "rt2", "expires_in": 3600},
    })
    await compat._patched_perform_refresh(authenticator)
    assert authenticator._access_token == "new"
    assert authenticator.refresh_token == "rt2"


async def test_outage_at_startup_does_not_start_a_reauth(
    hass, entry, transport, writes, platforms_off, monkeypatch
):
    """A Microsoft 5xx at sign-in: the poll fails and is retried, no reauth."""
    monkeypatch.setattr(coordinator_module, "_FIRST_REFRESH_RETRIES", (0,))
    family = _fake_family_safety("rt")
    create = AsyncMock(side_effect=[
        compat.TokenRefreshUnavailable("Microsoft sign-in service answered status=503"),
        family,
    ])
    with patch.object(coordinator_module.FamilySafety, "create", create):
        assert await integration.async_setup_entry(hass, entry)
        coordinator = hass.data[DOMAIN][entry.entry_id]
        await _settle(hass)
    assert create.await_count == 2
    assert coordinator.has_first_data
    assert _reauth_flows(hass, entry) == []


async def test_outage_mid_run_fails_the_poll_without_reauth(hass, transport):
    coordinator = _coordinator(hass)
    await coordinator.async_load_saved_screentime()
    family = _fake_family_safety("rt")
    with patch.object(
        coordinator_module.FamilySafety, "create", AsyncMock(return_value=family)
    ):
        await coordinator._async_update_data()
        family.update.side_effect = compat.TokenRefreshUnavailable(
            "Microsoft sign-in service answered status=503"
        )
        # Again and again: never a reauthentication.
        for _ in range(3):
            with pytest.raises(UpdateFailed):
                await coordinator._async_update_data()


async def test_invalid_grant_at_startup_still_starts_the_reauth(hass, transport):
    coordinator = _coordinator(hass)
    refused = compat.HttpException(
        "authentication failed during mobile token refresh", 400, "invalid_grant"
    )
    with (
        patch.object(coordinator_module.FamilySafety, "create", AsyncMock(side_effect=refused)),
        pytest.raises(ConfigEntryAuthFailed),
    ):
        await coordinator._async_update_data()


# --- 3. first data means stored data ----------------------------------------------
async def test_waiter_wakes_to_stored_data_when_the_token_rotated(hass, transport):
    """Saving the rotated token yields mid-poll; the waiter still sees the data."""
    coordinator = _coordinator(hass)
    await coordinator.async_load_saved_screentime()
    family = _fake_family_safety("rt")
    persist = coordinator._async_persist_current_auth

    async def slow_persist():
        for _ in range(5):
            await asyncio.sleep(0)
        await persist()

    seen: list[object] = []

    async def wait():
        assert await coordinator.async_wait_first_data(5)
        seen.append(coordinator.data)

    waiter = hass.async_create_task(wait())
    await asyncio.sleep(0)
    with (
        patch.object(coordinator_module.FamilySafety, "create", AsyncMock(return_value=family)),
        patch.object(coordinator, "_async_persist_current_auth", slow_persist),
    ):
        await coordinator.async_refresh()
    await asyncio.wait_for(waiter, 1)
    assert seen and seen[0] is not None and CHILD in seen[0]["accounts"]


async def test_pending_requests_are_kept_at_startup(hass):
    """create_with_access_token's request read is stored on the family object."""
    from pyfamilysafety.api import FamilySafetyAPI
    from pyfamilysafety.authenticator import Authenticator

    compat.apply_patches(hass)

    async def send_request(self, endpoint, **kwargs):
        if endpoint == "get_pending_requests":
            return {"status": 200, "json": {"pendingRequests": [
                {"id": "r1", "type": "DeviceScreenTime", "puid": CHILD},
                {"id": "r2", "type": "Other"},
            ]}}
        return {"status": 200, "json": {"members": []}}

    with (
        patch.object(FamilySafetyAPI, "send_request", send_request),
        patch.object(Authenticator, "perform_refresh", AsyncMock()),
    ):
        family = await compat.create_with_access_token("rt", "access", 3600, experimental=True)
        await family.api.end_session()
    assert [r["id"] for r in family.pending_requests] == ["r1"]
