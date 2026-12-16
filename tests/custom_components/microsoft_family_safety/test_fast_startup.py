"""Setup does not wait for Microsoft, and no lock lapses while it reads.

Setup used to await the first poll: about ten requests per child, over a
minute of Home Assistant's start. It now returns at once and the poll runs in
the background. These tests pin what must hold meanwhile: the holds are loaded
before setup returns, nothing is written to Microsoft until the first data is
in (service calls wait for it, and are refused if Microsoft stays out of
reach), and once the data is in, strict mode puts back a lock of ours that
Microsoft shows as gone. The children are read together, a few at a time.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

import custom_components.microsoft_family_safety as integration
from custom_components.microsoft_family_safety import coordinator as coordinator_module
from custom_components.microsoft_family_safety.const import (
    CONF_STRICT_MODE,
    CONF_XBOX_FEATURES,
    DOMAIN,
)
from custom_components.microsoft_family_safety.coordinator import (
    PLATFORM_HOLD_STORAGE_KEY,
    FamilySafetyDataUpdateCoordinator,
)
from custom_components.microsoft_family_safety.screen_time import iso_utc

from . import test_no_web_session as microsoft
from .test_no_web_session import CHILD, _account, _fake_family_safety, _store, transport  # noqa: F401

#: A write that would lift a lock: a mobile Cancel, or an Xbox release (type 100).
UNLOCKS = ({"overrideType": "Cancel"}, {"overrideType": 100})


@pytest.fixture
def writes(monkeypatch):
    """Every request with a body, as (method, host, path, body)."""
    sent: list[tuple[str, str, str, object]] = []
    answer = microsoft._answer

    def recording(method, url, body):
        if method != "GET":
            sent.append((method, url.host, url.path, body))
        return answer(method, url, body)

    monkeypatch.setattr(microsoft, "_answer", recording)
    return sent


def _unlocks(sent) -> list:
    return [
        w for w in sent
        if isinstance(w[3], dict)
        and any(all(w[3].get(k) == v for k, v in u.items()) for u in UNLOCKS)
    ]


def _locks(sent) -> list:
    return [
        w for w in sent
        if isinstance(w[3], dict) and w[3].get("overrideType") in ("BlockUntil", 2)
    ]


@pytest.fixture
def entry(hass, hass_storage) -> MockConfigEntry:
    """A linked entry with a confirmed lock of ours on Windows and on the Xbox."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"refresh_token": "rt", "signed_in_at": "2026-11-01T00:00:00"},
        options={
            CONF_XBOX_FEATURES: True,
            CONF_STRICT_MODE: True,
            "platforms": ["Windows", "Xbox"],
        },
    )
    entry.add_to_hass(hass)
    _store(hass_storage, f"{DOMAIN}.xbox.{entry.entry_id}", {"refresh_token": "xbox-rt"})
    until = iso_utc(dt_util.utcnow() + timedelta(hours=2))
    placed = iso_utc(dt_util.utcnow() - timedelta(hours=1))
    _store(hass_storage, f"{PLATFORM_HOLD_STORAGE_KEY}.{entry.entry_id}", {
        f"{CHILD}|{platform.lower()}": {
            "account_id": str(CHILD),
            "platform": platform,
            "prior": {"type": "none", "valid_until": None},
            "until": until,
            "confirmed": True,
            "confirmed_at": placed,
            "created": placed,
        }
        for platform in ("Windows", "Xbox")
    })
    return entry


class _Microsoft:
    """FamilySafety.create, held until ``answer()`` (or failing with ``error``)."""

    def __init__(self, error: Exception | None = None) -> None:
        self.gate = asyncio.Event()
        self.error = error
        self.calls = 0

    def answer(self) -> None:
        self.gate.set()

    async def create(self, **kwargs):
        self.calls += 1
        await self.gate.wait()
        if self.error is not None:
            raise self.error
        return _fake_family_safety(kwargs["token"])


@pytest.fixture
async def platforms_off(hass, entry):
    """Setup without the entity platforms and the dashboard cards (not under test).

    The entry is torn down afterwards as an unload would (timers, listeners).
    """
    with (
        patch.object(hass.config_entries, "async_forward_entry_setups", AsyncMock()),
        patch("custom_components.microsoft_family_safety.card.async_register_card", AsyncMock()),
    ):
        yield
    coordinator = hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    if coordinator is not None:
        await coordinator.async_shutdown()
    await entry._async_process_on_unload(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


async def _set_up(hass, entry, microsoft_side: _Microsoft) -> FamilySafetyDataUpdateCoordinator:
    with patch.object(coordinator_module.FamilySafety, "create", microsoft_side.create):
        assert await integration.async_setup_entry(hass, entry)
    return hass.data[DOMAIN][entry.entry_id]


async def _settle(hass) -> None:
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_setup_returns_before_microsoft_answers(
    hass, entry, transport, writes, platforms_off
):
    side = _Microsoft()
    with patch.object(coordinator_module.FamilySafety, "create", side.create):
        coordinator = await _set_up(hass, entry, side)
        # Setup is done, the first poll is still waiting for Microsoft.
        await asyncio.sleep(0)
        assert side.calls == 1
        assert coordinator.data is None
        assert not coordinator.has_first_data
        # The holds are in memory before anything else runs.
        assert coordinator.platform_hold(CHILD, "Windows")["confirmed"] is True
        assert coordinator.platform_hold(CHILD, "Xbox")["confirmed"] is True

        side.answer()
        await _settle(hass)

    assert coordinator.has_first_data
    assert CHILD in coordinator.data["accounts"]


async def test_no_lock_lapses_between_setup_and_the_first_poll(
    hass, entry, transport, writes, platforms_off
):
    """A restart never leaves a device unlocked.

    Microsoft shows neither lock of ours in force (as after a parent's or a
    glitch's cancel). Until the first data is in, nothing is written and a
    service call waits; once it is in, strict mode places both locks again.
    At no point is anything sent that would lift a lock.
    """
    side = _Microsoft()
    with patch.object(coordinator_module.FamilySafety, "create", side.create):
        coordinator = await _set_up(hass, entry, side)
        # An automation (or a person) asks for a lock while the first poll runs.
        call = hass.async_create_task(
            hass.services.async_call(
                DOMAIN, "lock_platform",
                {"account_id": str(CHILD), "platform": "Windows", "duration_hours": 1},
                blocking=True,
            )
        )
        for _ in range(20):
            await asyncio.sleep(0)
        assert not call.done()
        # Nothing at all went to Microsoft in the gap, let alone an unlock,
        # and no lock state is shown (no data: the entities do not exist yet).
        assert writes == []
        for platform in ("Windows", "Xbox"):
            assert coordinator.platform_hold_state(CHILD, platform)["hold"] == "ours"

        side.answer()
        await call
        await _settle(hass)

    assert _unlocks(writes) == []
    # Both held locks are in force again: Windows through the waiting call
    # (or strict mode), the Xbox through strict mode.
    hosts = {host for _, host, _, _ in _locks(writes)}
    assert hosts == {"mobileaggregator.family.microsoft.com", "xapprove.xboxlive.com"}
    assert coordinator.platform_hold(CHILD, "Windows")["confirmed"] is True
    assert coordinator.platform_hold(CHILD, "Xbox")["confirmed"] is True


async def test_microsoft_out_of_reach_fails_closed(
    hass, hass_storage, entry, transport, writes, platforms_off, monkeypatch
):
    """No data: an unlock is refused with nothing sent, and the holds stay stored."""
    monkeypatch.setattr(integration, "FIRST_DATA_WAIT", 0.05)
    monkeypatch.setattr(coordinator_module, "_FIRST_REFRESH_RETRIES", ())
    side = _Microsoft(error=coordinator_module.HttpException("Network unreachable"))
    side.answer()
    with patch.object(coordinator_module.FamilySafety, "create", side.create):
        coordinator = await _set_up(hass, entry, side)
        await _settle(hass)
        assert not coordinator.has_first_data
        assert not coordinator.last_update_success

        with pytest.raises(HomeAssistantError, match="nothing was changed"):
            await hass.services.async_call(
                DOMAIN, "unlock_platform",
                {"account_id": str(CHILD), "platform": "Xbox"},
                blocking=True,
            )

    assert writes == []
    stored = hass_storage[f"{PLATFORM_HOLD_STORAGE_KEY}.{entry.entry_id}"]["data"]
    assert set(stored) == {f"{CHILD}|windows", f"{CHILD}|xbox"}
    assert coordinator.platform_hold(CHILD, "Xbox")["confirmed"] is True


async def test_a_failed_first_poll_is_tried_again_soon(
    hass, entry, transport, writes, platforms_off, monkeypatch
):
    monkeypatch.setattr(coordinator_module, "_FIRST_REFRESH_RETRIES", (0, 0))
    created = _fake_family_safety("rt")
    create = AsyncMock(side_effect=[coordinator_module.HttpException("timeout"), created])
    with patch.object(coordinator_module.FamilySafety, "create", create):
        assert await integration.async_setup_entry(hass, entry)
        coordinator = hass.data[DOMAIN][entry.entry_id]
        await _settle(hass)
    assert create.await_count == 2
    assert coordinator.has_first_data


async def test_request_reauth_does_not_wait_for_the_first_poll(
    hass, entry, transport, platforms_off
):
    side = _Microsoft()
    with patch.object(coordinator_module.FamilySafety, "create", side.create):
        coordinator = await _set_up(hass, entry, side)
        with patch.object(coordinator, "async_request_reauth", AsyncMock()) as reauth:
            await asyncio.wait_for(
                hass.services.async_call(DOMAIN, "request_reauth", {}, blocking=True), 1
            )
        reauth.assert_awaited_once()
        side.answer()
        await _settle(hass)


# --- the poll itself -------------------------------------------------------------
def _children(count: int) -> list[SimpleNamespace]:
    children = []
    for index in range(count):
        child = _account()
        child.user_id = CHILD + index
        child.first_name = f"Child{index}"
        children.append(child)
    return children


async def test_children_are_read_together_a_few_at_a_time(hass, transport):
    entry = MockConfigEntry(domain=DOMAIN, data={"refresh_token": "rt"}, options={})
    entry.add_to_hass(hass)
    coordinator = FamilySafetyDataUpdateCoordinator(hass, entry)
    family = _fake_family_safety("rt")
    family.accounts = _children(5)
    running = 0
    most = 0

    async def slow_reads(account_id):
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.01)
        running -= 1
        return {"web_browsing": None, "screentime_policy": None}

    with (
        patch.object(coordinator_module.FamilySafety, "create", AsyncMock(return_value=family)),
        patch.object(coordinator, "_fetch_web_api_data", slow_reads),
    ):
        await coordinator.async_load_saved_screentime()
        data = await coordinator._async_update_data()

    assert most == coordinator_module._CHILD_CONCURRENCY
    # In roster order, whatever order the reads finished in.
    assert list(data["accounts"]) == [child.user_id for child in family.accounts]


async def test_the_first_poll_does_not_read_the_family_twice(hass, transport):
    """create() has just read every child: no api.update() right after it (#100)."""
    entry = MockConfigEntry(domain=DOMAIN, data={"refresh_token": "rt"}, options={})
    entry.add_to_hass(hass)
    coordinator = FamilySafetyDataUpdateCoordinator(hass, entry)
    family = _fake_family_safety("rt")
    with patch.object(
        coordinator_module.FamilySafety, "create", AsyncMock(return_value=family)
    ):
        await coordinator.async_load_saved_screentime()
        await coordinator._async_update_data()
        family.update.assert_not_awaited()
        await coordinator._async_update_data()
    family.update.assert_awaited_once()


async def test_a_childs_reads_are_sent_together(hass, transport):
    """The six mobile reads of one child start before any of them answers."""
    entry = MockConfigEntry(
        domain=DOMAIN, data={"refresh_token": "rt"}, options={CONF_XBOX_FEATURES: True}
    )
    entry.add_to_hass(hass)
    coordinator = FamilySafetyDataUpdateCoordinator(hass, entry)
    started: list[str] = []
    gate = asyncio.Event()

    def held(name):
        async def read(*args, **kwargs):
            started.append(name)
            await gate.wait()
            return None
        return read

    web_api = SimpleNamespace(
        get_web_browsing_settings=held("web"),
        get_content_settings=held("content"),
        get_app_limits_enabled=held("app_limits"),
        get_web_activity=held("activity"),
        get_mobile_xbox_screentime_policy=held("xbox"),
        get_screentime_policy=held("windows"),
    )
    coordinator.web_api = web_api
    reads = hass.async_create_task(coordinator._fetch_web_api_data(str(CHILD)))
    for _ in range(10):
        await asyncio.sleep(0)
    assert sorted(started) == sorted(
        ["web", "content", "app_limits", "activity", "xbox", "windows"]
    )
    gate.set()
    result = await reads
    assert result["screentime_policy"] is None
