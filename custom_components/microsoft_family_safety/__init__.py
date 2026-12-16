"""The Microsoft Family Safety integration."""
from __future__ import annotations

from datetime import datetime, timedelta
from functools import wraps
import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    ALL_SERVICES,
    DOMAIN,
    PLATFORMS,
    SERVICE_APPROVE_REQUEST,
    SERVICE_BLOCK_APP,
    SERVICE_BLOCK_WEBSITE,
    SERVICE_DENY_REQUEST,
    SERVICE_LOCK_PLATFORM,
    SERVICE_REMOVE_APP_TIME_LIMIT,
    SERVICE_REMOVE_WEBSITE,
    SERVICE_ALLOW_WEBSITE,
    SERVICE_SET_ACQUISITION_POLICY,
    SERVICE_SET_AGE_RATING,
    SERVICE_SET_APP_TIME_LIMIT,
    SERVICE_SET_SCREENTIME_INTERVALS,
    SERVICE_SET_SCREENTIME_LIMIT,
    SERVICE_TOGGLE_WEB_FILTER,
    SERVICE_UNBLOCK_APP,
    SERVICE_UNLOCK_PLATFORM,
    SERVICE_LOCK_ACCOUNT,
    SERVICE_UNLOCK_ACCOUNT,
    SERVICE_REQUEST_REAUTH,
    SERVICE_GET_SITES,
    SERVICE_PAUSE_APP,
    SERVICE_RESUME_APP,
    SERVICE_ADD_TIME_BONUS,
    SERVICE_CANCEL_TIME_BONUS,
    SERVICE_RESTORE_TODAY_ONLY,
    SERVICE_SYNC_SITE_LIST,
    SERVICE_PROBE_APP_POLICY,
    SERVICE_PROBE_XBOX_SCHEDULE,
    SERVICE_PROBE_XBOX_UNLINK,
    CONF_ALLOWED_USERS,
    SCREENTIME_PLATFORMS,
)
from .coordinator import FamilySafetyDataUpdateCoordinator, site_sync_store
from .permissions import async_require_admin, guard_service
from .site_sync import MAX_SYNC_DOMAINS, https_url
from .targeting import child_schema, resolve_account_id

_LOGGER = logging.getLogger(__name__)

# ──────────────────────────────────────────────────────────────────────
# Service Schemas
# ──────────────────────────────────────────────────────────────────────


def _platform(*choices: str):
    """A platform in any case (``xbox``, ``XBOX``), given on as the canonical choice."""
    by_key = {choice.casefold(): choice for choice in choices}

    def validate(value):
        choice = by_key.get(str(value).strip().casefold())
        if choice is None:
            raise vol.Invalid(f"platform must be one of {', '.join(choices)}")
        return choice

    return validate


SERVICE_BLOCK_APP_SCHEMA = child_schema({
    vol.Required("app_id"): cv.string,
})

SERVICE_LOCK_PLATFORM_SCHEMA = child_schema({
    vol.Required("platform"): _platform("Windows", "Xbox", "Mobile"),
    # No default here: giving both is an error, so the 24 h default is
    # applied in _lock_until once it is known that ``until`` is absent.
    vol.Optional("duration_hours"): vol.All(
        vol.Coerce(int), vol.Range(min=1, max=168)
    ),
    vol.Optional("until"): cv.datetime,
})

SERVICE_UNLOCK_PLATFORM_SCHEMA = child_schema({
    vol.Required("platform"): _platform("Windows", "Xbox", "Mobile"),
})

SERVICE_ADD_TIME_BONUS_SCHEMA = child_schema({
    vol.Optional("platform", default="Xbox"): _platform("Xbox", "Windows"),
    vol.Optional("minutes"): vol.All(vol.Coerce(int), vol.Range(min=1, max=1440)),
    vol.Optional("until"): cv.datetime,
    vol.Optional("replace_lock", default=False): cv.boolean,
})

SERVICE_CANCEL_TIME_BONUS_SCHEMA = child_schema({
    vol.Optional("platform", default="Xbox"): _platform("Xbox", "Windows"),
})

SERVICE_PROBE_XBOX_SCHEDULE_SCHEMA = vol.Schema({
    vol.Required("account_id"): cv.string,
})

SERVICE_PROBE_APP_POLICY_SCHEMA = vol.Schema({
    vol.Required("account_id"): cv.string,
    vol.Required("app_id"): cv.string,
})

SERVICE_APPROVE_REQUEST_SCHEMA = vol.Schema({
    vol.Required("request_id"): cv.string,
    vol.Optional("extension_minutes", default=60): vol.All(
        vol.Coerce(int), vol.Range(min=15, max=480)
    ),
})

SERVICE_DENY_REQUEST_SCHEMA = vol.Schema({
    vol.Required("request_id"): cv.string,
})

# Service schemas for the settings beyond pyfamilysafety

# day_of_week is required unless today_only is set (checked by the coordinator).
SERVICE_SET_SCREENTIME_LIMIT_SCHEMA = child_schema({
    vol.Optional("today_only", default=False): cv.boolean,
    vol.Optional("day_of_week"): vol.All(vol.Coerce(int), vol.Range(min=0, max=6)),
    vol.Required("hours"): vol.All(vol.Coerce(int), vol.Range(min=0, max=24)),
    vol.Optional("minutes", default=0): vol.All(vol.Coerce(int), vol.Range(min=0, max=59)),
    vol.Optional("platform", default="Windows"): _platform("Windows", "Xbox"),
})

SERVICE_SET_SCREENTIME_INTERVALS_SCHEMA = child_schema({
    vol.Optional("today_only", default=False): cv.boolean,
    vol.Optional("day_of_week"): vol.All(vol.Coerce(int), vol.Range(min=0, max=6)),
    vol.Required("start_hour"): vol.All(vol.Coerce(int), vol.Range(min=0, max=23)),
    vol.Optional("start_minute", default=0): vol.In([0, 30]),
    # 24 = midnight at the end of the day (with end_minute 0).
    vol.Required("end_hour"): vol.All(vol.Coerce(int), vol.Range(min=0, max=24)),
    vol.Optional("end_minute", default=0): vol.In([0, 30]),
    vol.Optional("platform", default="Windows"): _platform("Windows", "Xbox"),
})

SERVICE_SET_APP_TIME_LIMIT_SCHEMA = child_schema({
    vol.Required("app_id"): cv.string,
    vol.Required("app_name"): cv.string,
    vol.Optional("platform", default="windows"): _platform("windows", "xbox", "mobile"),
    vol.Required("hours"): vol.All(vol.Coerce(int), vol.Range(min=0, max=24)),
    vol.Optional("minutes", default=0): vol.All(vol.Coerce(int), vol.Range(min=0, max=59)),
    vol.Optional("start_time", default="07:00:00"): cv.string,
    vol.Optional("end_time", default="22:00:00"): cv.string,
})

SERVICE_REMOVE_APP_TIME_LIMIT_SCHEMA = child_schema({
    vol.Required("app_id"): cv.string,
    vol.Required("app_name"): cv.string,
    vol.Optional("platform", default="windows"): _platform("windows", "xbox", "mobile"),
})

# One site, or several (a list) applied one after the other.
_WEBSITES = vol.All(cv.ensure_list, [cv.string], vol.Length(min=1))

SERVICE_BLOCK_WEBSITE_SCHEMA = child_schema({
    vol.Required("website"): _WEBSITES,
})

SERVICE_REMOVE_WEBSITE_SCHEMA = child_schema({
    vol.Required("website"): _WEBSITES,
})

SERVICE_TOGGLE_WEB_FILTER_SCHEMA = child_schema({
    vol.Required("enabled"): cv.boolean,
})

SERVICE_SET_AGE_RATING_SCHEMA = child_schema({
    vol.Required("age"): vol.All(vol.Coerce(int), vol.Range(min=3, max=21)),
})

SERVICE_SET_ACQUISITION_POLICY_SCHEMA = child_schema({
    vol.Required("require_approval"): cv.boolean,
})

SERVICE_LOCK_ACCOUNT_SCHEMA = child_schema({})

SERVICE_UNLOCK_ACCOUNT_SCHEMA = child_schema({})

SERVICE_REQUEST_REAUTH_SCHEMA = vol.Schema({})

SERVICE_GET_SITES_SCHEMA = child_schema({})

#: Services that answer with data instead of changing anything.
_RESPONSE_SERVICES = frozenset({SERVICE_GET_SITES})
# Answer {"done": [...], "failed": [...]} when asked for a response.
_OPTIONAL_RESPONSE_SERVICES = frozenset({
    SERVICE_BLOCK_WEBSITE, SERVICE_ALLOW_WEBSITE, SERVICE_REMOVE_WEBSITE,
    # what the extra time did (#78)
    SERVICE_ADD_TIME_BONUS, SERVICE_CANCEL_TIME_BONUS,
    # {"prior", "applied"}: the override saved and the one sent
    SERVICE_LOCK_PLATFORM, SERVICE_UNLOCK_PLATFORM,
    # what the sync did: added, removed, kept, skipped
    SERVICE_SYNC_SITE_LIST,
})

_APP_IDS = vol.All(cv.ensure_list, [cv.string], vol.Length(min=1))

SERVICE_PAUSE_APP_SCHEMA = child_schema({
    vol.Required("apps"): _APP_IDS,
})

SERVICE_RESUME_APP_SCHEMA = child_schema({
    vol.Optional("apps"): _APP_IDS,
})

SERVICE_RESTORE_TODAY_ONLY_SCHEMA = child_schema({
    vol.Optional("platform"): _platform(*SCREENTIME_PLATFORMS),
})

SERVICE_SYNC_SITE_LIST_SCHEMA = child_schema({
    vol.Required("url"): https_url,
    vol.Optional("max_domains", default=MAX_SYNC_DOMAINS): vol.All(
        vol.Coerce(int), vol.Range(min=1, max=MAX_SYNC_DOMAINS)
    ),
    vol.Optional("stop", default=False): cv.boolean,
})

#: Services for administrators only, whatever the allowed-users option says:
#: sync_site_list downloads a URL from inside Home Assistant, and get_sites
#: answers with the list URLs it uses.
_ADMIN_SERVICES = frozenset({SERVICE_SYNC_SITE_LIST, SERVICE_GET_SITES})


#: How long a service call made while the first poll runs waits for its data
#: (a failed poll with no data yet ends the wait at once).
FIRST_DATA_WAIT = 120


def _after_first_data(hass: HomeAssistant, handler):
    """Run a service only once the entries have read their data from Microsoft.

    Setup returns before the first poll (see async_setup_entry). A call made
    while that poll is still to run or running waits for it, up to
    FIRST_DATA_WAIT seconds; once a poll has failed and none is running
    (Microsoft unreachable, a retry pending, a refused sign-in) it waits no
    longer. If the entry it goes to still has no data, it is refused and
    nothing is written: a lock is never sent half-informed, and no unlock or
    resume can lift a lock in force without the state it puts back.
    """

    @wraps(handler)
    async def wait_then_run(call: ServiceCall) -> Any:
        coordinators = [
            c for c in hass.data.get(DOMAIN, {}).values()
            if isinstance(c, FamilySafetyDataUpdateCoordinator)
        ]
        deadline = hass.loop.time() + FIRST_DATA_WAIT
        for coordinator in coordinators:
            await coordinator.async_wait_first_data(max(0.0, deadline - hass.loop.time()))
        return await handler(call)

    return wait_then_run


def _require_first_data(coordinator: FamilySafetyDataUpdateCoordinator) -> None:
    if not getattr(coordinator, "has_first_data", True):
        raise HomeAssistantError(
            "Microsoft Family Safety has not read its data from Microsoft yet "
            "(still starting, or Microsoft is unreachable); nothing was changed"
        )


def _get_coordinator(
    hass: HomeAssistant, account_id: str | None = None
) -> FamilySafetyDataUpdateCoordinator | None:
    """The coordinator whose roster holds ``account_id``, else the first one.

    With two Microsoft accounts configured, each entry has its own token: a
    call sent to the wrong one is refused by Microsoft.
    """
    coordinators = [
        c for c in hass.data.get(DOMAIN, {}).values()
        if isinstance(c, FamilySafetyDataUpdateCoordinator)
    ]
    for coordinator in coordinators:
        if account_id is not None and str(account_id) in (
            str(k) for k in ((coordinator.data or {}).get("accounts") or {})
        ):
            return coordinator
    return coordinators[0] if coordinators else None


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Microsoft Family Safety from a config entry."""
    coordinator = FamilySafetyDataUpdateCoordinator(hass, entry)

    # Load persisted screentime policies (for lock/unlock survival across
    # restarts) and the rotated refresh token.
    await coordinator.async_load_saved_screentime()
    # And the app states pause_app saved, for resume_app.
    await coordinator.app_pauser.async_load()

    # The holds (locks this integration placed), extra time and restore
    # points are loaded above, before anything else runs. The first poll is
    # not awaited here: it took over a minute of Home Assistant's start
    # (about ten requests per child). Until it succeeds no child entity
    # exists (the registry shows them unavailable) and the services wait for
    # it; the locks in force at Microsoft are untouched meanwhile.
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_create_background_task(
        hass,
        coordinator.async_first_refresh_in_background(),
        f"{DOMAIN} first refresh",
    )

    # The dashboard cards are a convenience: a failure there must not stop the integration.
    try:
        from .card import async_register_card

        await async_register_card(hass)
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Could not register the screen time dashboard cards")
    # Put today-only limit changes back at local midnight.
    entry.async_on_unload(coordinator.today_only.async_start())

    # Register services (only once)
    if not hass.services.has_service(DOMAIN, SERVICE_BLOCK_APP):
        _register_services(hass)

    # Reload on options change (e.g. update interval)
    _LOADED_OPTIONS[entry.entry_id] = _reload_relevant(entry.options)
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    return True


#: entry_id -> the options the entry was loaded with, minus those read live.
_LOADED_OPTIONS: dict[str, dict] = {}


def _reload_relevant(options) -> dict:
    """Options whose change needs a reload. The allowed users are read at each action."""
    return {k: v for k, v in dict(options).items() if k != CONF_ALLOWED_USERS}


async def _async_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload on an options change, unless only the allowed users changed."""
    if _LOADED_OPTIONS.get(entry.entry_id) == _reload_relevant(entry.options):
        return
    await hass.config_entries.async_reload(entry.entry_id)


def _bonus_until(data: dict) -> datetime:
    """When add_time_bonus's extra time ends: ``until``, or ``minutes`` from now."""
    if (data.get("until") is None) == (data.get("minutes") is None):
        raise ServiceValidationError("Give either minutes or until.")
    now = dt_util.now()
    if data.get("minutes") is not None:
        return now + timedelta(minutes=data["minutes"])
    until = data["until"]
    if until.tzinfo is None:
        until = until.replace(tzinfo=dt_util.get_default_time_zone())
    if until <= now:
        raise ServiceValidationError(f"until ({until.isoformat()}) is not in the future.")
    if until > now + timedelta(hours=24):
        raise ServiceValidationError("Extra time can be given for 24 hours at most.")
    return until


#: The longest platform lock, as for duration_hours.
_MAX_LOCK_HOURS = 168


def _lock_until(data: dict) -> datetime:
    """When a lock_platform lock ends: ``until``, or ``duration_hours`` from now."""
    if data.get("until") is not None and data.get("duration_hours") is not None:
        raise ServiceValidationError("Give either duration_hours or until, not both.")
    until = data.get("until")
    if until is None:
        return dt_util.now() + timedelta(hours=data.get("duration_hours") or 24)
    if until.tzinfo is None:
        # A time without offset is Home Assistant's local time.
        until = until.replace(tzinfo=dt_util.get_default_time_zone())
    if until <= dt_util.now():
        raise ServiceValidationError(f"until ({until.isoformat()}) is not in the future.")
    if until > dt_util.now() + timedelta(hours=_MAX_LOCK_HOURS):
        raise ServiceValidationError(
            f"until ({until.isoformat()}) is more than {_MAX_LOCK_HOURS} hours away."
        )
    return until


def _register_services(hass: HomeAssistant) -> None:
    """Register integration services.

    Each service maps to a coordinator method; the args extractor turns the
    validated service call data into positional arguments for that method.
    """

    def _app_allowance(data: dict) -> str:
        return f"{data['hours']:02d}:{data.get('minutes', 0):02d}:00"

    # (service name, schema, coordinator method, args extractor)
    services = [
        (SERVICE_BLOCK_APP, SERVICE_BLOCK_APP_SCHEMA, "async_block_app",
         lambda d: (d["account_id"], d["app_id"])),
        (SERVICE_UNBLOCK_APP, SERVICE_BLOCK_APP_SCHEMA, "async_unblock_app",
         lambda d: (d["account_id"], d["app_id"])),
        (SERVICE_LOCK_PLATFORM, SERVICE_LOCK_PLATFORM_SCHEMA, "async_lock_platform",
         lambda d: (d["account_id"], d["platform"], _lock_until(d))),
        (SERVICE_UNLOCK_PLATFORM, SERVICE_UNLOCK_PLATFORM_SCHEMA, "async_unlock_platform",
         lambda d: (d["account_id"], d["platform"])),
        (SERVICE_ADD_TIME_BONUS, SERVICE_ADD_TIME_BONUS_SCHEMA, "async_add_time_bonus",
         lambda d: (d["account_id"], d["platform"], _bonus_until(d), d["replace_lock"])),
        (SERVICE_CANCEL_TIME_BONUS, SERVICE_CANCEL_TIME_BONUS_SCHEMA,
         "async_cancel_time_bonus", lambda d: (d["account_id"], d["platform"])),
        (SERVICE_APPROVE_REQUEST, SERVICE_APPROVE_REQUEST_SCHEMA, "async_approve_request",
         lambda d: (d["request_id"], d.get("extension_minutes", 60) * 60)),
        (SERVICE_DENY_REQUEST, SERVICE_DENY_REQUEST_SCHEMA, "async_deny_request",
         lambda d: (d["request_id"],)),
        (SERVICE_SET_SCREENTIME_LIMIT, SERVICE_SET_SCREENTIME_LIMIT_SCHEMA,
         "async_set_screentime_limit",
         lambda d: (
             d["account_id"], d.get("day_of_week"), d["hours"], d.get("minutes", 0),
             d.get("platform", "Windows"), d.get("today_only", False),
         )),
        (SERVICE_SET_SCREENTIME_INTERVALS, SERVICE_SET_SCREENTIME_INTERVALS_SCHEMA,
         "async_set_screentime_intervals",
         lambda d: (
             d["account_id"], d.get("day_of_week"),
             d["start_hour"], d.get("start_minute", 0),
             d["end_hour"], d.get("end_minute", 0),
             d.get("platform", "Windows"), d.get("today_only", False),
         )),
        (SERVICE_SET_APP_TIME_LIMIT, SERVICE_SET_APP_TIME_LIMIT_SCHEMA,
         "async_set_app_time_limit",
         lambda d: (
             d["account_id"], d["app_id"], d["app_name"],
             d.get("platform", "windows"), _app_allowance(d),
             d.get("start_time", "07:00:00"), d.get("end_time", "22:00:00"),
         )),
        (SERVICE_REMOVE_APP_TIME_LIMIT, SERVICE_REMOVE_APP_TIME_LIMIT_SCHEMA,
         "async_remove_app_time_limit",
         lambda d: (
             d["account_id"], d["app_id"], d["app_name"],
             d.get("platform", "windows"),
         )),
        (SERVICE_BLOCK_WEBSITE, SERVICE_BLOCK_WEBSITE_SCHEMA, "async_block_website",
         lambda d: (d["account_id"], d["website"])),
        (SERVICE_REMOVE_WEBSITE, SERVICE_REMOVE_WEBSITE_SCHEMA, "async_remove_website",
         lambda d: (d["account_id"], d["website"])),
        (SERVICE_ALLOW_WEBSITE, SERVICE_BLOCK_WEBSITE_SCHEMA, "async_allow_website",
         lambda d: (d["account_id"], d["website"])),
        (SERVICE_TOGGLE_WEB_FILTER, SERVICE_TOGGLE_WEB_FILTER_SCHEMA,
         "async_toggle_web_filter",
         lambda d: (d["account_id"], d["enabled"])),
        (SERVICE_SET_AGE_RATING, SERVICE_SET_AGE_RATING_SCHEMA, "async_set_age_rating",
         lambda d: (d["account_id"], d["age"])),
        (SERVICE_SET_ACQUISITION_POLICY, SERVICE_SET_ACQUISITION_POLICY_SCHEMA,
         "async_set_acquisition_policy",
         lambda d: (d["account_id"], d["require_approval"])),
        (SERVICE_LOCK_ACCOUNT, SERVICE_LOCK_ACCOUNT_SCHEMA, "async_lock_account",
         lambda d: (d["account_id"],)),
        (SERVICE_UNLOCK_ACCOUNT, SERVICE_UNLOCK_ACCOUNT_SCHEMA, "async_unlock_account",
         lambda d: (d["account_id"],)),
        (SERVICE_REQUEST_REAUTH, SERVICE_REQUEST_REAUTH_SCHEMA, "async_request_reauth",
         lambda d: ()),
        (SERVICE_GET_SITES, SERVICE_GET_SITES_SCHEMA, "async_get_sites",
         lambda d: (d["account_id"],)),
        (SERVICE_RESTORE_TODAY_ONLY, SERVICE_RESTORE_TODAY_ONLY_SCHEMA,
         "async_restore_today_only",
         lambda d: (d["account_id"], d.get("platform"))),
        (SERVICE_SYNC_SITE_LIST, SERVICE_SYNC_SITE_LIST_SCHEMA, "async_sync_site_list",
         lambda d: (d["account_id"], d["url"], d["max_domains"], d["stop"])),
    ]

    def make_handler(method_name, extract_args, per_child, admin_only=False, waits=True):
        async def handler(call: ServiceCall) -> dict | None:
            if admin_only:
                await async_require_admin(hass, call)
            data = dict(call.data)
            if per_child:
                # account_id as before, or any entity of the child.
                data["account_id"] = resolve_account_id(hass, data)
            coordinator = _get_coordinator(hass, data.get("account_id"))
            if coordinator is None:
                raise HomeAssistantError("No Microsoft Family Safety coordinator available")
            if waits:
                _require_first_data(coordinator)
            try:
                result = await getattr(coordinator, method_name)(*extract_args(data))
            except HomeAssistantError:
                raise
            except Exception as err:  # noqa: BLE001 - report as a service error
                # A raw exception surfaced as HTTP 500 on the REST API and could
                # not be skipped with continue_on_error in automations (#54).
                raise HomeAssistantError(
                    f"Microsoft Family Safety {call.service} failed: {err}"
                ) from err
            if call.service in _RESPONSE_SERVICES or (
                call.service in _OPTIONAL_RESPONSE_SERVICES and call.return_response
            ):
                return result
            return None
        return handler

    async def probe_app_policy(call: ServiceCall) -> dict:
        """Diagnostic: every candidate read of one app's policy (no writes)."""
        await async_require_admin(hass, call)
        coordinator = _get_coordinator(hass, call.data["account_id"])
        if coordinator is None:
            raise HomeAssistantError("No Microsoft Family Safety coordinator available")
        return await coordinator.async_probe_app_policy(
            call.data["account_id"], call.data["app_id"]
        )

    hass.services.async_register(
        DOMAIN, SERVICE_PROBE_APP_POLICY,
        guard_service(hass, _after_first_data(hass, probe_app_policy)),
        schema=SERVICE_PROBE_APP_POLICY_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )

    async def probe_xbox_schedule(call: ServiceCall) -> dict:
        """Diagnostic: the raw xapprove schedule of one child (GET only)."""
        await async_require_admin(hass, call)
        coordinator = _get_coordinator(hass, call.data["account_id"])
        if coordinator is None:
            raise HomeAssistantError("No Microsoft Family Safety coordinator available")
        return await coordinator.async_probe_xbox_schedule(call.data["account_id"])

    async def probe_xbox_unlink(call: ServiceCall) -> None:
        """Diagnostic (fork only): forget the Xbox Family Settings link."""
        await async_require_admin(hass, call)
        for coordinator in hass.data.get(DOMAIN, {}).values():
            xbox_family = getattr(coordinator, "xbox_family", None)
            if xbox_family is not None:
                await xbox_family.async_unlink()
                await coordinator.async_request_refresh()

    hass.services.async_register(
        DOMAIN, SERVICE_PROBE_XBOX_UNLINK, guard_service(hass, probe_xbox_unlink),
        schema=vol.Schema({}),
    )

    hass.services.async_register(
        DOMAIN, SERVICE_PROBE_XBOX_SCHEDULE,
        guard_service(hass, _after_first_data(hass, probe_xbox_schedule)),
        schema=SERVICE_PROBE_XBOX_SCHEDULE_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )

    for name, schema, method, extract in services:
        per_child = schema not in (
            SERVICE_APPROVE_REQUEST_SCHEMA,
            SERVICE_DENY_REQUEST_SCHEMA,
            SERVICE_REQUEST_REAUTH_SCHEMA,
        )
        # request_reauth must work while the first poll fails on the sign-in.
        waits = name != SERVICE_REQUEST_REAUTH
        handler = make_handler(method, extract, per_child, name in _ADMIN_SERVICES, waits)
        hass.services.async_register(
            DOMAIN, name, guard_service(
                hass, _after_first_data(hass, handler) if waits else handler
            ),
            schema=schema,
            supports_response=(
                SupportsResponse.ONLY if name in _RESPONSE_SERVICES
                else SupportsResponse.OPTIONAL if name in _OPTIONAL_RESPONSE_SERVICES
                else SupportsResponse.NONE
            ),
        )

    # pause_app / resume_app answer with what they did, per app.
    def make_response_handler(method_name):
        async def handler(call: ServiceCall) -> ServiceResponse:
            # account_id, or any entity / device of the child, like the other services
            account_id = resolve_account_id(hass, dict(call.data))
            coordinator = _get_coordinator(hass, account_id)
            if coordinator is None:
                raise HomeAssistantError("No Microsoft Family Safety coordinator available")
            _require_first_data(coordinator)
            try:
                return await getattr(coordinator, method_name)(
                    account_id, call.data.get("apps")
                )
            except HomeAssistantError:
                raise
            except Exception as err:  # noqa: BLE001 - report as a service error
                raise HomeAssistantError(
                    f"Microsoft Family Safety {call.service} failed: {err}"
                ) from err
        return handler

    for name, schema, method in (
        (SERVICE_PAUSE_APP, SERVICE_PAUSE_APP_SCHEMA, "async_pause_app"),
        (SERVICE_RESUME_APP, SERVICE_RESUME_APP_SCHEMA, "async_resume_app"),
    ):
        hass.services.async_register(
            DOMAIN, name, guard_service(
                hass, _after_first_data(hass, make_response_handler(method))
            ),
            schema=schema, supports_response=SupportsResponse.OPTIONAL,
        )


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete what this entry kept on disk: the Xbox Family Settings refresh
    token, the platform holds and extra time records, the paused apps, the
    site-list sync record and the today-only changes waiting to be put back."""
    from homeassistant.helpers import issue_registry as ir
    from homeassistant.helpers.storage import Store

    from .app_pause import AppPauser
    from .coordinator import (
        PLATFORM_HOLD_STORAGE_KEY,
        STORAGE_VERSION,
        TIME_BONUS_STORAGE_KEY,
    )
    from .today_only import today_only_store
    from .xbox_family_api import XboxFamilyAPI

    await XboxFamilyAPI(hass, entry.entry_id).async_unlink()
    await AppPauser(hass, entry.entry_id).async_remove()
    ir.async_delete_issue(hass, DOMAIN, f"xbox_link_{entry.entry_id}")
    await Store(
        hass, STORAGE_VERSION, f"{PLATFORM_HOLD_STORAGE_KEY}.{entry.entry_id}"
    ).async_remove()
    await Store(
        hass, STORAGE_VERSION, f"{TIME_BONUS_STORAGE_KEY}.{entry.entry_id}"
    ).async_remove()
    await today_only_store(hass, entry.entry_id).async_remove()
    await site_sync_store(hass, entry.entry_id).async_remove()


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if unload_ok:
        coordinator = hass.data[DOMAIN].pop(entry.entry_id)
        await coordinator.async_cleanup()

        # Unregister services if no more entries
        if not hass.data[DOMAIN]:
            for service in ALL_SERVICES:
                hass.services.async_remove(DOMAIN, service)

    return unload_ok
