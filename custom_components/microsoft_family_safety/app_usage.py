"""Per-app usage for the app list attributes: compact, small enough for the recorder.

Microsoft's mobile API gives each app's minutes used today (pyfamilysafety's
``Application.usage``), already polled for the app block switches.
"""
from __future__ import annotations

from typing import Any

#: An app used less than this today is left out of the most used apps.
MIN_RANKED_MINUTES = 1.0

#: App id prefix -> platform, first match wins. Microsoft gives each platform
#: its own id for an app: a game is x:<id> on the Xbox and appx:/win32: on
#: Windows. A Windows app can also be listed as x:windowsplt:<id>, so that
#: prefix comes before the plain x: of the Xbox.
_PLATFORM_PREFIXES = (
    ("x:windowsplt:", "Windows"),
    ("x:", "Xbox"),
    ("appx:", "Windows"),
    ("win32:", "Windows"),
    ("a:", "Mobile"),
)


def app_platform(app_id: str) -> str | None:
    """The platform an app id belongs to, from its prefix."""
    app_id = str(app_id).lower()
    for prefix, platform in _PLATFORM_PREFIXES:
        if app_id.startswith(prefix):
            return platform
    return None


def top_apps(applications: list[dict[str, Any]] | None, count: int) -> list[dict[str, Any]]:
    """The ``count`` apps used most today, most first, leaving out the barely used."""
    ranked = sorted(
        (
            app for app in applications or []
            if isinstance(app, dict) and (app.get("usage_minutes") or 0) >= MIN_RANKED_MINUTES
        ),
        key=lambda app: app.get("usage_minutes") or 0,
        reverse=True,
    )
    return ranked[: max(count, 0)]


def apps_attribute(
    applications: list[dict[str, Any]] | None, *, used_only: bool = False
) -> list[dict[str, Any]]:
    """A compact app list: ``{package, name, minutes, platform}``, most used first.

    ``package`` is Microsoft's app id, which carries the platform, so an app
    on two platforms is two entries; ``platform`` (Windows, Xbox, Mobile or
    None) says which. ``minutes`` is today's use. No icons, so the list stays
    small.
    """
    apps = [
        {
            "package": app["app_id"],
            "name": app.get("app_name") or app["app_id"],
            "minutes": round(float(app.get("usage_minutes") or 0), 1),
            "platform": app_platform(app["app_id"]),
        }
        for app in applications or []
        if isinstance(app, dict) and app.get("app_id")
    ]
    if used_only:
        apps = [app for app in apps if app["minutes"] > 0]
    return sorted(apps, key=lambda app: (-app["minutes"], app["name"].lower()))


def usage_summary(applications: list[dict[str, Any]] | None) -> dict[str, Any]:
    """A short summary of a child's apps, small enough for the recorder."""
    apps = [app for app in applications or [] if isinstance(app, dict)]
    blocked = [app.get("app_name") or app.get("app_id") for app in apps if app.get("blocked")]
    return {
        "blocked_count": len(blocked),
        "blocked_apps": blocked[:20],
        "top_apps": [
            {"app_name": app.get("app_name"), "usage_minutes": app.get("usage_minutes")}
            for app in top_apps(apps, 5)
        ],
    }

