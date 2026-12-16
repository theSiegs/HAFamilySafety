"""The start reads less and reads together.

- A saved access token that is still valid is used, no token refresh at the
  start (one took 13.9 s); one about to expire, or of another refresh token,
  is not.
- The access token is saved with the rotated refresh token.
- The family members load together, a few at a time (they loaded one after
  the other, about 17 s for three children), in roster order.
- A member's device and app usage reports are read together.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import time
from unittest.mock import AsyncMock, patch

from pyfamilysafety.account import Account
from pyfamilysafety.api import FamilySafetyAPI
from pyfamilysafety.authenticator import Authenticator
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.microsoft_family_safety import _pyfamilysafety_compat as compat
from custom_components.microsoft_family_safety import coordinator as coordinator_module
from custom_components.microsoft_family_safety.const import DOMAIN
from custom_components.microsoft_family_safety.coordinator import (
    FamilySafetyDataUpdateCoordinator,
)

from .test_no_web_session import _fake_family_safety, _store

SIGNED_IN = {"refresh_token": "rt", "signed_in_at": "2026-11-01T00:00:00"}


def _entry(hass) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, data=dict(SIGNED_IN), options={})
    entry.add_to_hass(hass)
    return entry


def _saved_token(hass, hass_storage, entry, *, left: float, refresh_token: str = "rotated") -> None:
    anchor = FamilySafetyDataUpdateCoordinator(hass, entry)._entry_auth_anchor()
    _store(hass_storage, f"{DOMAIN}.auth.{entry.entry_id}", {
        "anchor": anchor,
        "refresh_token": refresh_token,
        "access_token": "saved-access",
        "access_expires_at": time.time() + left,
    })


async def _set_up_api(hass, entry):
    coordinator = FamilySafetyDataUpdateCoordinator(hass, entry)
    create = AsyncMock(return_value=_fake_family_safety("rotated"))
    reuse = AsyncMock(return_value=_fake_family_safety("rotated"))
    with (
        patch.object(coordinator_module.FamilySafety, "create", create),
        patch.object(coordinator_module, "create_with_access_token", reuse),
    ):
        await coordinator.async_load_saved_screentime()
        await coordinator._async_setup_api()
    return coordinator, create, reuse


async def test_a_valid_saved_access_token_is_used_without_a_refresh(hass, hass_storage):
    entry = _entry(hass)
    _saved_token(hass, hass_storage, entry, left=3600)
    _, create, reuse = await _set_up_api(hass, entry)
    create.assert_not_awaited()
    reuse.assert_awaited_once()
    refresh_token, access, left = reuse.await_args.args
    assert (refresh_token, access) == ("rotated", "saved-access")
    assert 3500 < left <= 3600
    assert reuse.await_args.kwargs == {"experimental": True}


async def test_an_almost_expired_access_token_is_refreshed(hass, hass_storage):
    entry = _entry(hass)
    _saved_token(hass, hass_storage, entry, left=300)
    _, create, reuse = await _set_up_api(hass, entry)
    reuse.assert_not_awaited()
    assert create.await_args.kwargs["token"] == "rotated"
    assert create.await_args.kwargs["use_refresh_token"] is True


async def test_no_saved_access_token_refreshes_as_before(hass, hass_storage):
    entry = _entry(hass)
    _, create, reuse = await _set_up_api(hass, entry)
    reuse.assert_not_awaited()
    assert create.await_args.kwargs["token"] == "rt"


async def test_a_new_sign_in_does_not_use_the_old_access_token(hass, hass_storage):
    entry = _entry(hass)
    _saved_token(hass, hass_storage, entry, left=3600)
    # A reauthentication stores a new refresh token (and sign-in time) in the entry.
    hass.config_entries.async_update_entry(
        entry, data={"refresh_token": "new", "signed_in_at": "2026-12-16T00:00:00"}
    )
    _, create, reuse = await _set_up_api(hass, entry)
    reuse.assert_not_awaited()
    assert create.await_args.kwargs["token"] == "new"


async def test_the_access_token_is_saved_with_the_refresh_token(hass, hass_storage):
    entry = _entry(hass)
    coordinator, _, _ = await _set_up_api(hass, entry)
    authenticator = coordinator.api.api.authenticator
    authenticator.access_token = "fresh-access"
    authenticator.expires = datetime.now() + timedelta(hours=24)
    await coordinator._async_persist_current_auth()
    saved = hass_storage[f"{DOMAIN}.auth.{entry.entry_id}"]["data"]
    assert saved["refresh_token"] == "rotated"
    assert saved["access_token"] == "fresh-access"
    assert abs(saved["access_expires_at"] - (time.time() + 86400)) < 5
    # And read back on the next start.
    again = FamilySafetyDataUpdateCoordinator(hass, entry)
    await again.async_load_saved_screentime()
    access, left = again._saved_access_token("rotated")
    assert access == "fresh-access" and left > 86000


async def test_create_with_access_token_sends_no_token_request(hass):
    compat.apply_patches(hass)
    sent: list[str] = []

    async def send_request(self, endpoint, *args, **kwargs):
        sent.append(endpoint)
        if endpoint == "get_accounts":
            return {"json": {"members": []}}
        return {"json": {"pendingRequests": []}}

    with (
        patch.object(FamilySafetyAPI, "send_request", send_request),
        patch.object(Authenticator, "perform_refresh", AsyncMock()) as refresh,
    ):
        family = await compat.create_with_access_token(
            "rt", "access", 3600, experimental=True
        )
        await family.api.end_session()
    refresh.assert_not_awaited()
    assert sorted(sent) == ["get_accounts", "get_pending_requests"]
    authenticator = family.api.authenticator
    assert authenticator.refresh_token == "rt"
    assert compat.authenticator_access_token_expired(authenticator) is False
    assert family.accounts == [] and family.experimental is True


def _member(index: int) -> dict:
    return {
        "id": 1000 + index, "role": "Child", "profilePicUrl": None,
        "isDigitalSafetyEnabled": True,
        "user": {"firstName": f"Child{index}", "lastName": "Rivera"},
    }


async def test_members_load_together_a_few_at_a_time(hass):
    compat.apply_patches(hass)
    running = 0
    most = 0

    async def update(self):
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.01)
        running -= 1

    raw = {"members": [_member(i) for i in range(5)] + [
        {**_member(9), "isDigitalSafetyEnabled": False},
    ]}
    with patch.object(Account, "update", update):
        accounts = await Account.from_dict(object(), raw, True)
    assert most == compat.MEMBER_CONCURRENCY
    assert [a.user_id for a in accounts] == [1000 + i for i in range(5)]
    assert accounts[0].first_name == "Child0" and accounts[0].experimental is True


async def test_usage_reports_are_read_together(hass):
    compat.apply_patches(hass)
    started: list[str] = []
    gate = asyncio.Event()

    class Api:
        async def send_request(self, endpoint, **kwargs):
            started.append(endpoint)
            await gate.wait()
            if endpoint == "get_user_device_screentime_usage":
                return {"json": {"deviceUsageAggregates": {"totalScreenTime": 60000, "dailyAverage": 30000}}}
            return {"json": {"appActivity": []}}

    account = Account(Api())
    account.user_id = 1000
    task = hass.async_create_task(account.get_screentime_usage())
    for _ in range(5):
        await asyncio.sleep(0)
    assert sorted(started) == ["get_user_app_screentime_usage", "get_user_device_screentime_usage"]
    gate.set()
    await task
    assert account.today_screentime_usage == 60000
    assert account.average_screentime_usage == 30000
    assert account.application_usage == {"appActivity": []}
