#!/usr/bin/env python3

import atexit
import base64
import json
import os
import socket
import ssl
import subprocess  # nosec B404 - external CLI helpers are intentional
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import paho.mqtt.client as mqtt
import psutil  # type: ignore[import-untyped]
import websocket  # type: ignore[import-untyped]
from packaging.version import InvalidVersion, Version
from pulse import __version__, audio, display
from pulse.config_persist import ConfigPersister, persist_preference
from pulse.location_resolver import resolve_location
from pulse.mqtt_discovery import build_button_entity, build_number_entity, build_select_entity
from pulse.network import check_network, status_payload
from pulse.outdoor_weather import OutdoorWeatherClient
from pulse.overlay import (
    DEFAULT_FONT_STACK,
    DEFAULT_SLEEP_WAKE_SECONDS,
    OVERLAY_FONT_DEFAULT_OPTION,
    ClockConfig,
    OverlayChange,
    OverlayStateManager,
    OverlayTheme,
    parse_clock_config,
    resolve_clock_date_format,
)
from pulse.overlay_server import OverlayHttpServer, OverlayServerConfig
from pulse.overlay_themes import (
    is_known_theme,
    normalize_theme,
    theme_font_stack,
    theme_label,
    theme_names,
)
from pulse.sound_library import SoundLibrary
from pulse.speaker import SpeakerConfig, check_speaker
from pulse.stock_ticker import (
    TICKER_HOURS_MODES,
    StockTicker,
    annotate_staleness,
    parse_symbols,
    ticker_visible,
    us_market_phase,
)
from pulse.utils import parse_bool, parse_int, sanitize_hostname_for_entity_id
from pulse.weather_alerts import (
    WeatherAlertClient,
    parse_banner_minutes,
    parse_exclusions,
    parse_min_severity,
    parse_tiers,
)


@dataclass(frozen=True)
class Topics:
    home: str
    goto: str
    goto_with_overlay: str
    update: str
    reboot: str
    volume: str
    brightness: str
    day_brightness: str
    night_brightness: str
    device: str
    availability: str
    update_availability: str
    telemetry: str
    overlay_refresh: str
    overlay_font_command: str
    overlay_font_state: str
    overlay_theme_command: str
    overlay_theme_state: str


@dataclass(frozen=True)
class DevToolsConfig:
    discovery_url: str
    timeout: float


@dataclass(frozen=True)
class AssistantTopics:
    base: str
    schedules_state: str
    alarms_active: str
    timers_active: str
    reminders_active: str
    command: str
    info_card: str
    heartbeat: str
    available: str


def _parse_sleep_wake_seconds(raw: str | None) -> int:
    """Seconds a tap holds the overlay awake during the sleep window.

    0 disables tap-to-wake. Anything else is floored at 5s: a mistyped 1 would put the
    screen back to black before a hand finished moving, which reads as a broken kiosk
    rather than as a short timeout.
    """
    seconds = parse_int(raw, DEFAULT_SLEEP_WAKE_SECONDS)
    if seconds <= 0:
        return 0
    return max(5, seconds)


@dataclass(frozen=True)
class OverlayConfig:
    enabled: bool
    bind_address: str
    port: int
    allowed_origins: tuple[str, ...]
    clocks: tuple[ClockConfig, ...]
    theme: str  # named token set from pulse/overlay_themes.py
    accent_color: str  # per-device accent override; "" = the theme's accent
    show_notification_bar: bool
    clock_24h: bool
    clock_date_format: str
    font_choice: str  # overlay font picked on-screen or from HA ("" = use the theme's)
    clock_font_choice: str  # clock font picked separately ("" = follow the overlay font)
    auth_token: str | None
    ticker_enabled: bool
    ticker_symbols: tuple[str, ...]
    ticker_interval: int
    ticker_interval_closed: int
    ticker_afterhours: bool
    ticker_hours: str  # "always" | "market" | "extended" — when the bar is visible
    ticker_speed: int
    ticker_emoji: bool
    ticker_label_mode: str
    ticker_api_key: str | None
    ticker_stale_after: int  # seconds before a quote is marked stale (0 disables)
    weather_alerts_enabled: bool  # show a pill/banner for active NWS alerts (US only)
    weather_alerts_tiers: tuple[str, ...]  # subset of warning/watch/advisory/statement
    weather_alerts_min_severity: str  # NWS severity floor: extreme|severe|moderate|minor|unknown
    weather_alerts_exclude: tuple[str, ...]  # NWS event names to never show
    weather_alerts_interval: int  # seconds between polls of api.weather.gov
    weather_alerts_banner_minutes: int  # BANNER_ALWAYS | 0 = pill only | N minutes
    weather_alerts_rotate_seconds: int  # seconds per alert when several are active; 0 = top one only
    weather_alerts_contact: str  # contact string for the NWS-required User-Agent
    weather_alerts_sound: bool  # chime once when an alert first appears
    weather_alerts_sound_id: str  # any sound id from the library (or a path to a .wav/.ogg)
    # Resolved once at startup from PULSE_LOCATION; None when it can't be resolved, which
    # disables the feature rather than guessing at coordinates.
    weather_alerts_latitude: float | None
    weather_alerts_longitude: float | None
    outdoor_weather_enabled: bool  # current temp + sky beside the room name over the clock
    outdoor_weather_interval: int  # seconds between Open-Meteo polls
    outdoor_weather_units: str  # PULSE_WEATHER_UNITS: auto | imperial | metric
    outdoor_weather_base_url: str  # PULSE_WEATHER_BASE_URL, shared with the assistant
    outdoor_weather_nws: bool  # location is in the US, so NWS station observations exist
    outdoor_weather_entity: str  # optional HA temperature sensor that wins over NWS/Open-Meteo
    outdoor_weather_sensor_interval: int  # seconds between polls when a local source is in use
    outdoor_weather_ecowitt: str  # optional Ecowitt gateway host, read over the LAN
    outdoor_weather_mqtt_topic: str  # optional MQTT topic carrying an outdoor temperature
    outdoor_weather_mqtt_unit: str  # C | F, unit of bare numbers / generic keys on that topic
    outdoor_weather_mqtt_key: str  # optional JSON field (dotted path) holding the temperature
    speaker_alert: bool  # show a badge when the configured speaker is unreachable
    speaker_interval: int  # seconds between reachability checks
    # Reused from the Bluetooth autoconnect settings — the badge and bin/bt-autoconnect.sh
    # must agree on which speaker this room owns, so they read the same two variables.
    bt_autoconnect: bool
    bt_mac: str
    speaker_sink: str  # substring of the expected wired sink; empty disables that check
    network_pill: bool  # show the always-on WiFi/Ethernet pill at the left of the bar
    network_interval: int  # seconds between connectivity readings
    # Sleep mode: "HH:MM" wall-clock window where the overlay goes black with a large
    # dim clock. Either end empty disables it.
    sleep_start: str
    sleep_end: str
    sleep_wake_seconds: int  # seconds a tap restores the normal overlay; 0 = no wake


@dataclass(frozen=True)
class EnvConfig:
    mqtt_host: str
    mqtt_port: int
    mqtt_username: str | None
    mqtt_password: str | None
    mqtt_tls_enabled: bool
    mqtt_cert: str | None
    mqtt_key: str | None
    mqtt_ca_cert: str | None
    pulse_url: str
    hostname: str
    friendly_name: str
    manufacturer: str
    model: str
    sw_version: str | None
    topics: Topics
    devtools: DevToolsConfig
    version_source_url: str
    version_checks_per_day: int
    telemetry_interval_seconds: int
    volume_feedback_enabled: bool
    media_player_entity: str | None
    ha_base_url: str
    ha_token: str
    ha_verify_ssl: bool
    assistant_topics: AssistantTopics
    overlay: OverlayConfig


@dataclass(frozen=True)
class TelemetryDescriptor:
    key: str
    name: str
    unit: str | None
    device_class: str | None
    state_class: str | None
    icon: str | None
    precision: int | None = None
    entity_category: str | None = "diagnostic"
    expose_sensor: bool = True


# GitHub API for latest release version
DEFAULT_VERSION_SOURCE_URL = "https://api.github.com/repos/weirdtangent/pulse-os/releases/latest"
DEFAULT_VERSION_CHECKS_PER_DAY = 12
ALLOWED_VERSION_CHECK_COUNTS = {2, 4, 6, 8, 12, 24}
DEFAULT_TELEMETRY_INTERVAL_SECONDS = 15
MIN_TELEMETRY_INTERVAL_SECONDS = 5
PLAYING_STATES = frozenset({"playing", "buffering", "on"})

TELEMETRY_SENSORS: list[TelemetryDescriptor] = [
    TelemetryDescriptor(
        key="uptime_hours",
        name="Uptime",
        unit="h",
        device_class="duration",
        state_class="total_increasing",
        icon="mdi:timer",
        precision=2,
    ),
    TelemetryDescriptor(
        key="cpu_usage",
        name="CPU Usage",
        unit="%",
        device_class=None,
        state_class="measurement",
        icon="mdi:cpu-64-bit",
        precision=1,
    ),
    TelemetryDescriptor(
        key="cpu_temperature",
        name="CPU Temperature",
        unit="°C",
        device_class="temperature",
        state_class="measurement",
        icon="mdi:thermometer",
        precision=1,
    ),
    TelemetryDescriptor(
        key="memory_usage",
        name="Memory Usage",
        unit="%",
        device_class=None,
        state_class="measurement",
        icon="mdi:memory",
        precision=1,
    ),
    TelemetryDescriptor(
        key="disk_percent",
        name="Disk Usage",
        unit="%",
        device_class=None,
        state_class="measurement",
        icon="mdi:harddisk",
        precision=1,
    ),
    TelemetryDescriptor(
        key="load_avg_1m",
        name="Load Avg (1m)",
        unit=None,
        device_class=None,
        state_class="measurement",
        icon="mdi:chart-line",
        precision=2,
    ),
    TelemetryDescriptor(
        key="load_avg_5m",
        name="Load Avg (5m)",
        unit=None,
        device_class=None,
        state_class="measurement",
        icon="mdi:chart-line",
        precision=2,
    ),
    TelemetryDescriptor(
        key="load_avg_15m",
        name="Load Avg (15m)",
        unit=None,
        device_class=None,
        state_class="measurement",
        icon="mdi:chart-line",
        precision=2,
    ),
    TelemetryDescriptor(
        key="volume",
        name="Audio Volume",
        unit="%",
        device_class=None,
        state_class="measurement",
        icon="mdi:volume-high",
        expose_sensor=False,
    ),
    TelemetryDescriptor(
        key="brightness",
        name="Screen Brightness",
        unit="%",
        device_class=None,
        state_class="measurement",
        icon="mdi:brightness-6",
        expose_sensor=False,
    ),
    TelemetryDescriptor(
        key="now_playing",
        name="Now Playing",
        unit=None,
        device_class=None,
        state_class=None,
        icon="mdi:music-note",
        precision=None,
        entity_category=None,
    ),
    # "playing", "paused" or "idle". now_playing keeps its text while paused so the overlay
    # card stays up; the assistant mutes the wake word only while this says "playing".
    TelemetryDescriptor(
        key="playback_state",
        name="Playback State",
        unit=None,
        device_class=None,
        state_class=None,
        icon="mdi:play-pause",
        precision=None,
        entity_category=None,
        expose_sensor=False,
    ),
]

# The clock's "inherit" choice, distinct from the overlay's "Theme default".
OVERLAY_CLOCK_FONT_DEFAULT_OPTION = "Same as overlay"
# Sentinel so _resolve_font_stack can tell "no argument" from an explicit None.
_UNSET = object()
FONT_DETECT_TIMEOUT_SECONDS = 6


def _normalize_font_name(name: str) -> str:
    cleaned = " ".join(name.strip().split())
    cleaned = cleaned.strip('"').strip("'")
    return cleaned


def _quote_font_name(name: str) -> str:
    cleaned = _normalize_font_name(name)
    escaped = cleaned.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"' if escaped else ""


# A CSS stack that ends in a real family and no generic has nowhere to go if that family
# is missing: the browser drops to its own default, which is not the same thing on every
# platform. PULSE_OVERLAY_FONT_FAMILY is normally a bare name ("Inter"), and the shipped
# default names a font that is not installed on a Pi, so the display quietly rendered in
# Chromium's fallback rather than anything anyone chose.
_CSS_GENERIC_FAMILIES = ("sans-serif", "serif", "monospace", "cursive", "fantasy", "system-ui")


def _with_generic_fallback(font_stack: str) -> str:
    stack = (font_stack or "").strip() or DEFAULT_FONT_STACK
    # Compare whole entries, not substrings: "DejaVu Serif" contains "serif", so a
    # substring test reads a real family as a generic and skips the fallback that family
    # needs. Split on commas and strip quotes so only an actual generic entry counts.
    entries = {entry.strip().strip("\"'").lower() for entry in stack.split(",")}
    if entries & set(_CSS_GENERIC_FAMILIES):
        return stack
    return f'{stack}, sans-serif, "Noto Color Emoji"'


def _extract_primary_font(font_stack: str) -> str | None:
    for token in font_stack.split(","):
        candidate = _normalize_font_name(token)
        if candidate:
            return candidate
    return None


# Families fontconfig reports that are not usable as a UI typeface: symbol, dingbat, math,
# and emoji sets. Picking one renders the overlay as gibberish, and on a 720px kiosk every
# extra entry pushes the font list further up the screen. Text faces are all kept, including
# the URW/Nimbus clones — those are perfectly good choices, just unfashionable ones.
_NON_TEXT_FONT_FAMILIES = {
    "d050000l",  # URW Dingbats
    "standard symbols ps",
    "dejavu math tex gyre",
    "noto color emoji",
    "noto emoji",
    "droid sans fallback",  # CJK fallback, not a display face
    "z003",  # URW Chancery, a script face that is unreadable at overlay sizes
}


def _is_non_text_font(name: str) -> bool:
    return name.strip().casefold() in _NON_TEXT_FONT_FAMILIES


def _detect_installed_fonts() -> list[str]:
    try:
        result = subprocess.run(  # nosec B603 B607 - hardcoded command array
            ["fc-list", ":", "family"],
            capture_output=True,
            text=True,
            check=False,
            timeout=FONT_DETECT_TIMEOUT_SECONDS,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return []
    fonts: dict[str, str] = {}
    for line in result.stdout.splitlines():
        raw = line.strip()
        if not raw:
            continue
        for token in raw.split(","):
            name = _normalize_font_name(token)
            if not name:
                continue
            key = name.casefold()
            fonts.setdefault(key, name)
    return sorted(fonts.values(), key=str.casefold)


def log(message: str) -> None:
    print(f"[kiosk-mqtt] {message}", flush=True)


BACKLIGHT_DEFAULT_DAY = 85
BACKLIGHT_DEFAULT_NIGHT = 25

# Home Assistant recovery: an HA restart leaves the kiosk browser stranded on a
# stale or errored dashboard and it never recovers on its own. These bound the
# unreachable -> reachable transition that triggers an automatic reload.
HA_RECOVERY_MIN_OUTAGE_SECONDS = 120
HA_RECOVERY_SETTLE_SECONDS = 45
HA_RECOVERY_MIN_INTERVAL_SECONDS = 600
HA_RECOVERY_PROBE_TIMEOUT_SECONDS = 5


def _parse_backlight_conf() -> dict[str, str]:
    """Parse the backlight config file into a dict of key/value pairs."""
    values: dict[str, str] = {}
    try:
        with display.CONF_PATH.open(encoding="utf-8") as handle:
            for raw_line in handle:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                values[key.strip().upper()] = val.strip()
    except FileNotFoundError:
        pass
    except OSError:
        # If the file cannot be read, fall back to defaults.
        pass
    return values


def _load_backlight_targets() -> tuple[int, int]:
    """Load day/night brightness targets from environment or backlight config."""

    def _to_int(raw: str | None, default: int) -> int:
        try:
            return max(0, min(100, int(float(raw if raw is not None else default))))
        except (ValueError, TypeError):
            return default

    env_day = os.environ.get("PULSE_DAY_BRIGHTNESS")
    env_night = os.environ.get("PULSE_NIGHT_BRIGHTNESS")
    if env_day is not None or env_night is not None:
        return _to_int(env_day, BACKLIGHT_DEFAULT_DAY), _to_int(env_night, BACKLIGHT_DEFAULT_NIGHT)

    values = _parse_backlight_conf()
    day = _to_int(values.get("DAY_BRIGHTNESS") or values.get("DAY"), BACKLIGHT_DEFAULT_DAY)
    night = _to_int(values.get("NIGHT_BRIGHTNESS") or values.get("NIGHT"), BACKLIGHT_DEFAULT_NIGHT)
    return day, night


def _persist_backlight_value(
    persisters: tuple[ConfigPersister, ...],
    key: str,
    value: int,
    *,
    logger: Any,
) -> None:
    """Persist a single backlight value to all known config files."""
    for persister in persisters:
        try:
            persister.update(key, str(value))
            logger(f"backlight-config: queued {key}={value} for persistence in {persister._config_path}")  # noqa: SLF001
        except Exception as exc:
            logger(f"backlight-config: failed to queue {key} update: {exc}")


def _decode_brightness_payload(
    payload: bytes,
    label: str,
    *,
    logger: Any,
) -> int | None:
    """Decode a brightness payload (0-100), logging on error."""
    try:
        value_str = payload.decode("utf-8", errors="ignore").strip()
        value = int(float(value_str))
        return max(0, min(100, value))
    except (ValueError, TypeError):
        logger(f"{label}: invalid payload '{payload!r}', expected 0-100")
        return None


def load_config() -> EnvConfig:
    mqtt_host = os.environ.get("MQTT_HOST", "localhost")
    mqtt_port = int(os.environ.get("MQTT_PORT", "1883"))
    raw_mqtt_user = os.environ.get("MQTT_USER") or os.environ.get("MQTT_USERNAME")
    mqtt_username = raw_mqtt_user.strip() if raw_mqtt_user else None
    raw_mqtt_pass = os.environ.get("MQTT_PASS") or os.environ.get("MQTT_PASSWORD")
    mqtt_password = raw_mqtt_pass.strip() if raw_mqtt_pass else None
    mqtt_tls_enabled = parse_bool(os.environ.get("MQTT_TLS_ENABLED"), False)
    mqtt_cert = (os.environ.get("MQTT_CERT") or "").strip() or None
    mqtt_key = (os.environ.get("MQTT_KEY") or "").strip() or None
    mqtt_ca_cert = (os.environ.get("MQTT_CA_CERT") or "").strip() or None
    hostname = os.environ.get("PULSE_HOSTNAME") or os.uname().nodename
    pulse_url = _ensure_pulse_host_param(os.environ.get("PULSE_URL", ""), hostname)
    friendly_name = os.environ.get("PULSE_NAME") or hostname.replace("-", " ").title()
    manufacturer = os.environ.get("PULSE_MANUFACTURER", "Pulse")
    model = os.environ.get("PULSE_MODEL", "Pulse Kiosk")
    sw_version = os.environ.get("PULSE_VERSION") or __version__

    topics = Topics(
        home=f"pulse/{hostname}/kiosk/home",
        goto=f"pulse/{hostname}/kiosk/url/set",
        goto_with_overlay=f"pulse/{hostname}/kiosk/url-with-overlay/set",
        update=f"pulse/{hostname}/kiosk/update",
        reboot=f"pulse/{hostname}/kiosk/reboot",
        volume=f"pulse/{hostname}/audio/volume/set",
        brightness=f"pulse/{hostname}/display/brightness/set",
        day_brightness=f"pulse/{hostname}/display/day_brightness/set",
        night_brightness=f"pulse/{hostname}/display/night_brightness/set",
        device=f"homeassistant/device/{hostname}/config",
        availability=f"homeassistant/device/{hostname}/availability",
        update_availability=f"pulse/{hostname}/kiosk/update/availability",
        telemetry=f"pulse/{hostname}/telemetry",
        overlay_refresh=f"pulse/{hostname}/overlay/refresh",
        overlay_font_command=f"pulse/{hostname}/overlay/font/set",
        overlay_font_state=f"pulse/{hostname}/overlay/font/state",
        overlay_theme_command=f"pulse/{hostname}/overlay/theme/set",
        overlay_theme_state=f"pulse/{hostname}/overlay/theme/state",
    )

    devtools = DevToolsConfig(
        discovery_url=os.environ.get("CHROMIUM_DEVTOOLS_URL", "http://localhost:9222/json"),
        timeout=float(os.environ.get("CHROMIUM_DEVTOOLS_TIMEOUT", "3")),
    )

    overlay_enabled = parse_bool(os.environ.get("PULSE_OVERLAY_ENABLED"), True)
    overlay_port = int(os.environ.get("PULSE_OVERLAY_PORT", "8800"))
    overlay_bind = (os.environ.get("PULSE_OVERLAY_BIND") or "0.0.0.0").strip() or "0.0.0.0"  # nosec B104
    overlay_allowed_raw = os.environ.get("PULSE_OVERLAY_ALLOWED_ORIGINS", "*")
    overlay_allowed_origins = tuple(origin.strip() for origin in overlay_allowed_raw.split(",") if origin.strip()) or (
        "*",
    )
    overlay_clock_spec = None
    resolved = resolve_location(
        os.environ.get("PULSE_LOCATION"),
        language=(os.environ.get("PULSE_LANGUAGE") or "en").strip().lower() or "en",
        what3words_api_key=(os.environ.get("WHAT3WORDS_API_KEY") or "").strip() or None,
    )
    if resolved and resolved.timezone:
        overlay_clock_spec = f"{resolved.timezone}={friendly_name}"
    overlay_theme = normalize_theme(os.environ.get("PULSE_OVERLAY_THEME"))
    # Separate from the theme's own font on purpose: the theme is never rewritten, so
    # "Theme default" always means the same thing and a font picked on-screen can always
    # be undone. A pick used to be written over the configured default stack, which
    # destroyed it permanently the first time anyone touched the picker.
    overlay_font_choice = (os.environ.get("PULSE_OVERLAY_FONT") or "").strip()
    overlay_clock_font_choice = (os.environ.get("PULSE_OVERLAY_CLOCK_FONT") or "").strip()
    overlay_clocks = parse_clock_config(
        overlay_clock_spec,
        default_label=friendly_name,
        log=log,
    )
    ticker_label_raw = (os.environ.get("PULSE_TICKER_LABEL") or "auto").strip().lower()
    ticker_label_mode = ticker_label_raw if ticker_label_raw in {"name", "ticker", "auto"} else "auto"
    ticker_hours_raw = (os.environ.get("PULSE_TICKER_HOURS") or "market").strip().lower()
    ticker_hours = ticker_hours_raw if ticker_hours_raw in TICKER_HOURS_MODES else "market"
    overlay_config = OverlayConfig(
        enabled=overlay_enabled,
        bind_address=overlay_bind,
        port=overlay_port,
        allowed_origins=overlay_allowed_origins,
        clocks=overlay_clocks,
        theme=overlay_theme,
        accent_color=(os.environ.get("PULSE_OVERLAY_ACCENT_COLOR") or "").strip(),
        show_notification_bar=parse_bool(os.environ.get("PULSE_OVERLAY_NOTIFICATION_BAR"), True),
        clock_24h=parse_bool(os.environ.get("PULSE_OVERLAY_CLOCK_24H"), False),
        clock_date_format=resolve_clock_date_format(os.environ.get("PULSE_OVERLAY_CLOCK_DATE_FORMAT")),
        font_choice=overlay_font_choice,
        clock_font_choice=overlay_clock_font_choice,
        auth_token=(os.environ.get("PULSE_OVERLAY_AUTH_TOKEN") or "").strip() or None,
        ticker_enabled=parse_bool(os.environ.get("PULSE_TICKER_ENABLED"), False),
        ticker_symbols=tuple(parse_symbols(os.environ.get("PULSE_TICKER_SYMBOLS")) or ["^SPX", "^DJI", "^NDX"]),
        ticker_interval=max(15, parse_int(os.environ.get("PULSE_TICKER_INTERVAL"), 60)),
        ticker_interval_closed=max(60, parse_int(os.environ.get("PULSE_TICKER_INTERVAL_CLOSED"), 900)),
        ticker_afterhours=parse_bool(os.environ.get("PULSE_TICKER_AFTERHOURS"), True),
        ticker_hours=ticker_hours,
        ticker_speed=max(10, parse_int(os.environ.get("PULSE_TICKER_SPEED"), 60)),
        ticker_emoji=parse_bool(os.environ.get("PULSE_TICKER_EMOJI"), True),
        ticker_label_mode=ticker_label_mode,
        ticker_api_key=(os.environ.get("PULSE_TICKER_API_KEY") or "").strip() or None,
        ticker_stale_after=max(0, parse_int(os.environ.get("PULSE_TICKER_STALE_AFTER"), 300)),
        weather_alerts_enabled=parse_bool(os.environ.get("PULSE_WEATHER_ALERTS_ENABLED"), False),
        weather_alerts_tiers=parse_tiers(os.environ.get("PULSE_WEATHER_ALERTS_TIERS")),
        weather_alerts_min_severity=parse_min_severity(os.environ.get("PULSE_WEATHER_ALERTS_MIN_SEVERITY")),
        weather_alerts_exclude=parse_exclusions(os.environ.get("PULSE_WEATHER_ALERTS_EXCLUDE")),
        # Floor of 60s out of courtesy to a free, unauthenticated public API; NWS issues
        # products on the order of minutes, so polling faster buys nothing.
        weather_alerts_interval=max(60, parse_int(os.environ.get("PULSE_WEATHER_ALERTS_INTERVAL"), 300)),
        weather_alerts_banner_minutes=parse_banner_minutes(os.environ.get("PULSE_WEATHER_ALERTS_BANNER_MINUTES")),
        weather_alerts_rotate_seconds=max(0, parse_int(os.environ.get("PULSE_WEATHER_ALERTS_ROTATE_SECONDS"), 30)),
        weather_alerts_contact=(os.environ.get("PULSE_WEATHER_ALERTS_CONTACT") or "").strip(),
        weather_alerts_sound=parse_bool(os.environ.get("PULSE_WEATHER_ALERTS_SOUND"), False),
        weather_alerts_sound_id=(os.environ.get("PULSE_SOUND_WEATHER_ALERT") or "notify-two-tone").strip(),
        weather_alerts_latitude=resolved.latitude if resolved else None,
        weather_alerts_longitude=resolved.longitude if resolved else None,
        outdoor_weather_enabled=parse_bool(os.environ.get("PULSE_OVERLAY_OUTDOOR_TEMP"), True),
        # Open-Meteo only refreshes its current conditions every 15 minutes, so the floor
        # keeps a typo from hammering a free service for numbers that cannot have changed.
        outdoor_weather_interval=max(300, parse_int(os.environ.get("PULSE_OVERLAY_OUTDOOR_TEMP_INTERVAL"), 900)),
        outdoor_weather_units=(os.environ.get("PULSE_WEATHER_UNITS") or "auto").strip().lower(),
        outdoor_weather_nws=bool(resolved and (resolved.country_code or "").upper() == "US"),
        outdoor_weather_entity=(os.environ.get("PULSE_OVERLAY_OUTDOOR_TEMP_ENTITY") or "").strip(),
        # A local HA read is cheap, so the sensor can be polled far faster than the public
        # services; 15s floor keeps a typo from spinning the thread.
        outdoor_weather_sensor_interval=max(
            15, parse_int(os.environ.get("PULSE_OVERLAY_OUTDOOR_TEMP_SENSOR_INTERVAL"), 60)
        ),
        outdoor_weather_ecowitt=(os.environ.get("PULSE_OVERLAY_OUTDOOR_TEMP_ECOWITT") or "").strip(),
        outdoor_weather_mqtt_topic=(os.environ.get("PULSE_OVERLAY_OUTDOOR_TEMP_MQTT") or "").strip(),
        outdoor_weather_mqtt_unit=(os.environ.get("PULSE_OVERLAY_OUTDOOR_TEMP_MQTT_UNIT") or "C").strip(),
        outdoor_weather_mqtt_key=(os.environ.get("PULSE_OVERLAY_OUTDOOR_TEMP_MQTT_KEY") or "").strip(),
        outdoor_weather_base_url=(
            os.environ.get("PULSE_WEATHER_BASE_URL") or "https://api.open-meteo.com/v1/forecast"
        ).strip(),
        sleep_start=(os.environ.get("PULSE_SLEEP_START") or "").strip(),
        sleep_end=(os.environ.get("PULSE_SLEEP_END") or "").strip(),
        # Floor of 5s so a mistyped 1 can't make the wake useless; 0 still disables.
        sleep_wake_seconds=_parse_sleep_wake_seconds(os.environ.get("PULSE_SLEEP_WAKE_SECONDS")),
        speaker_alert=parse_bool(os.environ.get("PULSE_SPEAKER_ALERT"), True),
        # Floor of 15s matches the bt-autoconnect timer cadence; polling faster than the
        # thing doing the reconnecting only burns CPU on a Pi.
        speaker_interval=max(15, parse_int(os.environ.get("PULSE_SPEAKER_INTERVAL"), 60)),
        bt_autoconnect=parse_bool(os.environ.get("PULSE_BLUETOOTH_AUTOCONNECT"), True),
        bt_mac=(os.environ.get("PULSE_BT_MAC") or "").strip(),
        speaker_sink=(os.environ.get("PULSE_SPEAKER_SINK") or "").strip(),
        network_pill=parse_bool(os.environ.get("PULSE_NETWORK_PILL"), True),
        # Every read is a handful of sysfs files and two ioctls, so this is cheap enough
        # to run often; 30s is fast enough that a link going bad shows up while somebody
        # is still standing in front of the display. The 10s floor is there only to stop
        # a typo'd config from spinning the poll thread.
        network_interval=max(10, parse_int(os.environ.get("PULSE_NETWORK_INTERVAL"), 30)),
    )

    version_source_url = os.environ.get("PULSE_VERSION_SOURCE_URL", DEFAULT_VERSION_SOURCE_URL)
    raw_checks = os.environ.get("PULSE_VERSION_CHECKS_PER_DAY")
    version_checks_per_day = DEFAULT_VERSION_CHECKS_PER_DAY
    if raw_checks is not None:
        try:
            candidate = int(raw_checks)
        except ValueError:
            candidate = DEFAULT_VERSION_CHECKS_PER_DAY
        if candidate in ALLOWED_VERSION_CHECK_COUNTS:
            version_checks_per_day = candidate

    telemetry_interval_seconds = max(
        MIN_TELEMETRY_INTERVAL_SECONDS,
        int(os.environ.get("PULSE_TELEMETRY_INTERVAL_SECONDS", DEFAULT_TELEMETRY_INTERVAL_SECONDS)),
    )

    volume_feedback_enabled = parse_bool(os.environ.get("PULSE_VOLUME_TEST_SOUND"), default=True)

    media_player_entity: str | None = (os.environ.get("PULSE_MEDIA_PLAYER_ENTITY") or "").strip()
    if not media_player_entity:
        sanitized = sanitize_hostname_for_entity_id(hostname)
        media_player_entity = f"media_player.{sanitized}"

    ha_base_url = (os.environ.get("HOME_ASSISTANT_BASE_URL") or "").strip()
    ha_token = (os.environ.get("HOME_ASSISTANT_TOKEN") or "").strip()
    ha_verify_ssl = parse_bool(os.environ.get("HOME_ASSISTANT_VERIFY_SSL"), default=True)
    if not ha_base_url or not ha_token:
        media_player_entity = None

    assistant_base = f"pulse/{hostname}/assistant"
    assistant_topics = AssistantTopics(
        base=assistant_base,
        schedules_state=f"{assistant_base}/schedules/state",
        alarms_active=f"{assistant_base}/alarms/active",
        timers_active=f"{assistant_base}/timers/active",
        reminders_active=f"{assistant_base}/reminders/active",
        command=f"{assistant_base}/schedules/command",
        info_card=f"{assistant_base}/info_card",
        heartbeat=f"{assistant_base}/assistant/heartbeat",
        available=f"{assistant_base}/assistant/available",
    )

    return EnvConfig(
        mqtt_host=mqtt_host,
        mqtt_port=mqtt_port,
        mqtt_username=mqtt_username,
        mqtt_password=mqtt_password,
        mqtt_tls_enabled=mqtt_tls_enabled,
        mqtt_cert=mqtt_cert,
        mqtt_key=mqtt_key,
        mqtt_ca_cert=mqtt_ca_cert,
        pulse_url=pulse_url,
        hostname=hostname,
        friendly_name=friendly_name,
        manufacturer=manufacturer,
        model=model,
        sw_version=sw_version,
        topics=topics,
        devtools=devtools,
        version_source_url=version_source_url,
        version_checks_per_day=version_checks_per_day,
        telemetry_interval_seconds=telemetry_interval_seconds,
        volume_feedback_enabled=volume_feedback_enabled,
        media_player_entity=media_player_entity,
        ha_base_url=ha_base_url,
        ha_token=ha_token,
        ha_verify_ssl=ha_verify_ssl,
        assistant_topics=assistant_topics,
        overlay=overlay_config,
    )


def _is_valid_ip(ip: str | None) -> bool:
    return bool(ip) and not ip.startswith("127.") and ip != "0.0.0.0" if ip else False  # nosec B104 - local service


def detect_ip_address(hostname: str) -> str | None:
    ip_env = os.environ.get("PULSE_IP_ADDRESS")
    if _is_valid_ip(ip_env):
        return ip_env

    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("1.1.1.1", 80))
        candidate = sock.getsockname()[0]
        sock.close()
        if _is_valid_ip(candidate):
            return candidate
    except OSError:
        pass

    try:
        candidate = socket.gethostbyname(hostname)
        if _is_valid_ip(candidate):
            return candidate
    except socket.gaierror:
        pass

    return None


def detect_mac_address() -> str | None:
    mac_env = os.environ.get("PULSE_MAC_ADDRESS")
    if mac_env:
        return mac_env
    node = uuid.getnode()
    if (node >> 40) % 2:
        return None
    return ":".join(f"{(node >> ele) & 0xFF:02X}" for ele in range(40, -1, -8))


def _ensure_pulse_host_param(url: str, hostname: str | None) -> str:
    if not url or not hostname:
        return url
    parsed = urllib.parse.urlparse(url)
    query_items = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    if any(key == "pulse_host" for key, _ in query_items):
        return url
    query_items.append(("pulse_host", hostname))
    new_query = urllib.parse.urlencode(query_items)
    return urllib.parse.urlunparse(parsed._replace(query=new_query))


def _is_mqtt_success(reason_code) -> bool:
    try:
        if hasattr(reason_code, "is_success"):
            return bool(reason_code.is_success())
        if hasattr(reason_code, "is_good"):
            return bool(reason_code.is_good())
        candidate = reason_code
        if hasattr(reason_code, "value"):
            candidate = reason_code.value
        if isinstance(candidate, str):
            normalized = candidate.strip().lower()
            if normalized in {"success", "granted qos0", "granted qos 0"}:
                return True
            try:
                candidate = int(normalized, 0)
            except ValueError:
                return False
        return int(candidate) == 0
    except Exception:  # pragma: no cover - defensive guard
        return False


def build_device_info(config: EnvConfig) -> dict[str, Any]:
    info: dict[str, Any] = {
        "identifiers": [f"pulse:{config.hostname}"],
        "name": config.friendly_name,
        "manufacturer": config.manufacturer,
        "model": config.model,
    }

    if config.sw_version:
        info["sw_version"] = config.sw_version

    connections: list[list[str]] = [["host", config.hostname]]

    ip_address = detect_ip_address(config.hostname)
    if ip_address:
        connections.append(["ip address", ip_address])

    mac_address = detect_mac_address()
    if mac_address:
        connections.append(["mac address", mac_address])

    if connections:
        info["connections"] = connections

    return info


def normalize_url(raw: str | bytes) -> str | None:
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="ignore")
    url = (raw or "").strip()
    if not url:
        return None

    parsed = urllib.parse.urlparse(url)
    if parsed.scheme in ("http", "https"):
        return url

    if not parsed.scheme:
        return f"http://{url}"

    return url


class KioskMqttListener:
    def __init__(self, config: EnvConfig):
        self.config = config
        self.device_info = build_device_info(config)
        self.origin = self._build_origin()
        self.update_lock = threading.Lock()
        self.reboot_lock = threading.Lock()
        self._mqtt_publish_lock = threading.Lock()
        self.repo_dir = "/opt/pulse-os"
        self.local_version = self._detect_local_version()
        self.latest_remote_version: str | None = None
        self.update_available = False
        self._overlay_update_active = False
        self._update_state_lock = threading.Lock()
        self._update_interval_seconds = self._calculate_update_interval_seconds(config.version_checks_per_day)
        self._update_checker_thread: threading.Thread | None = None
        self._update_checker_lock = threading.Lock()
        self._update_checker_stop_event = threading.Event()
        self._mqtt_client: mqtt.Client | None = None
        self._telemetry_lock = threading.Lock()
        self._telemetry_thread: threading.Thread | None = None
        self._telemetry_stop_event = threading.Event()
        self._ticker_lock = threading.Lock()
        self._ticker_thread: threading.Thread | None = None
        self._ticker_stop_event = threading.Event()
        self._stock_ticker: StockTicker | None = None
        self._weather_alerts_lock = threading.Lock()
        self._weather_alerts_thread: threading.Thread | None = None
        self._weather_alerts_stop_event = threading.Event()
        self._weather_alert_client: WeatherAlertClient | None = None
        self._weather_alert_sound_path: Path | None = None
        self._outdoor_weather_lock = threading.Lock()
        self._outdoor_weather_thread: threading.Thread | None = None
        self._outdoor_weather_stop_event = threading.Event()
        self._outdoor_weather_client: OutdoorWeatherClient | None = None
        self._speaker_lock = threading.Lock()
        self._speaker_thread: threading.Thread | None = None
        self._speaker_stop_event = threading.Event()
        self._speaker_offline_streak = 0
        self._network_lock = threading.Lock()
        self._network_thread: threading.Thread | None = None
        self._network_stop_event = threading.Event()
        self._watchdog_thread: threading.Thread | None = None
        self._watchdog_stop_event = threading.Event()
        self._last_mqtt_ok: float = time.monotonic()
        self._last_reboot_attempt: float = 0.0
        self._last_assistant_heartbeat: float = time.monotonic()
        self._assistant_available: bool = True
        self._last_assistant_restart_attempt: float = 0.0
        self._ha_ssl_context = self._build_ha_ssl_context()
        self._last_now_playing_error: float = 0.0
        self._last_now_playing_art_key: str = ""
        self._last_now_playing_art: str = ""
        self._ha_unreachable_since: float | None = None
        self._ha_pending_home_since: float | None = None
        self._ha_pending_outage: float = 0.0
        # None, not 0.0: time.monotonic() starts near boot, so a 0.0 sentinel would
        # make the rate limiter suppress the FIRST legitimate reload for 10 minutes.
        self._last_ha_recovery_home: float | None = None
        self._last_navigated_url: str | None = None
        self.assistant_topics = config.assistant_topics
        self.overlay_config = config.overlay
        self.overlay_state: OverlayStateManager | None = None
        self._overlay_theme: OverlayTheme | None = None
        self._overlay_http: OverlayHttpServer | None = None
        self._overlay_topic_handlers: dict[str, Any] = {}
        self._overlay_theme_name = self.overlay_config.theme
        self._default_font_stack = self._theme_font_stack()
        self._overlay_font_override: str | None = self.overlay_config.font_choice or None
        self._overlay_clock_font_override: str | None = self.overlay_config.clock_font_choice or None
        # Fold the saved pick in at startup. These used to be the same config variable, so
        # the stack already contained the choice; now that they are separate, the override
        # has to be resolved here or a picked font is forgotten on every restart.
        self._current_font_stack = self._resolve_font_stack()
        self._font_options: list[str] = []
        self._font_option_set: set[str] = set()
        self._refresh_font_options()
        # Brightness control is available only if a backlight is detected
        self._brightness_supported = display.get_current_brightness() is not None
        # Day/night brightness targets (loaded from config/env, updated via MQTT)
        self._backlight_persisters = (
            ConfigPersister(),  # main pulse.conf
            ConfigPersister(config_path=display.CONF_PATH),  # generated backlight conf for scheduler
        )
        self._day_brightness, self._night_brightness = _load_backlight_targets()
        overlay_host = self.overlay_config.bind_address
        if overlay_host in {"0.0.0.0", "::"}:  # nosec B104 - local service
            overlay_host = "localhost"
        if ":" in overlay_host and not overlay_host.startswith("["):
            overlay_host = f"[{overlay_host}]"
        base_overlay_url = f"http://{overlay_host}:{self.overlay_config.port}"
        # Absolute, not relative. The photo card injects the overlay into an iframe via
        # srcdoc, and an about:srcdoc document inherits the PARENT's base URL -- which is
        # the Home Assistant dashboard, not this kiosk. A relative endpoint would post to
        # HA and quietly 404.
        self._overlay_stop_endpoint = f"{base_overlay_url}/overlay/stop"
        self._overlay_info_endpoint = f"{base_overlay_url}/overlay/info-card"
        self._overlay_sleep_wake_endpoint = f"{base_overlay_url}/overlay/sleep-wake"

        if self.overlay_config.enabled:
            self.overlay_state = OverlayStateManager(self.overlay_config.clocks)
            if self.overlay_config.ticker_enabled and self.overlay_config.ticker_symbols:
                self._stock_ticker = StockTicker(
                    self.overlay_config.ticker_symbols,
                    afterhours=self.overlay_config.ticker_afterhours,
                    api_key=self.overlay_config.ticker_api_key,
                    log=self.log,
                )
            if (
                self.overlay_config.weather_alerts_enabled
                and self.overlay_config.weather_alerts_latitude is not None
                and self.overlay_config.weather_alerts_longitude is not None
            ):
                self._weather_alert_client = WeatherAlertClient(
                    self.overlay_config.weather_alerts_latitude,
                    self.overlay_config.weather_alerts_longitude,
                    tiers=self.overlay_config.weather_alerts_tiers,
                    min_severity=self.overlay_config.weather_alerts_min_severity,
                    exclude=self.overlay_config.weather_alerts_exclude,
                    contact=self.overlay_config.weather_alerts_contact,
                    log=self.log,
                )
            elif self.overlay_config.weather_alerts_enabled:
                self.log("weather-alerts: enabled but PULSE_LOCATION did not resolve — alerts disabled")
            if self._weather_alert_client and self.overlay_config.weather_alerts_sound:
                self._weather_alert_sound_path = self._resolve_weather_alert_sound()
            # Same coordinates as the alerts: both resolve PULSE_LOCATION once at startup.
            if (
                self.overlay_config.outdoor_weather_enabled
                and self.overlay_config.weather_alerts_latitude is not None
                and self.overlay_config.weather_alerts_longitude is not None
            ):
                self._outdoor_weather_client = OutdoorWeatherClient(
                    self.overlay_config.weather_alerts_latitude,
                    self.overlay_config.weather_alerts_longitude,
                    units=self.overlay_config.outdoor_weather_units,
                    base_url=self.overlay_config.outdoor_weather_base_url,
                    # Measured temperature from the nearest NWS station; US-only, so
                    # elsewhere the Open-Meteo model reading stands alone.
                    use_nws=self.overlay_config.outdoor_weather_nws,
                    contact=self.overlay_config.weather_alerts_contact,
                    # A sensor on the property, read through HA, beats both of the above.
                    ha_entity=self.overlay_config.outdoor_weather_entity,
                    ha_base_url=self.config.ha_base_url,
                    ha_token=self.config.ha_token,
                    ha_verify_ssl=self.config.ha_verify_ssl,
                    # No HA? An Ecowitt gateway on the LAN, or any MQTT topic, works too.
                    ecowitt_host=self.overlay_config.outdoor_weather_ecowitt,
                    mqtt_topic=self.overlay_config.outdoor_weather_mqtt_topic,
                    mqtt_unit=self.overlay_config.outdoor_weather_mqtt_unit,
                    mqtt_key=self.overlay_config.outdoor_weather_mqtt_key,
                    # Open-Meteo / NWS keep their slow cadence even when the loop runs
                    # every minute for the sensor.
                    public_interval=self.overlay_config.outdoor_weather_interval,
                    log=self.log,
                )
                if self.overlay_config.outdoor_weather_entity and not self._outdoor_weather_client.uses_ha_sensor:
                    self.log(
                        "outdoor-weather: PULSE_OVERLAY_OUTDOOR_TEMP_ENTITY is set but "
                        "HOME_ASSISTANT_BASE_URL/TOKEN are not — using NWS/Open-Meteo"
                    )
            elif self.overlay_config.outdoor_weather_enabled:
                self.log("outdoor-weather: enabled but PULSE_LOCATION did not resolve — temperature hidden")
            self._overlay_theme = self._build_overlay_theme(self._current_font_stack)
            self._overlay_topic_handlers = {
                self.assistant_topics.schedules_state: self._handle_overlay_schedule_state,
                self.assistant_topics.alarms_active: lambda payload: self._handle_overlay_active_event(
                    "alarm", payload
                ),
                self.assistant_topics.timers_active: lambda payload: self._handle_overlay_active_event(
                    "timer", payload
                ),
                self.assistant_topics.reminders_active: lambda payload: self._handle_overlay_active_event(
                    "reminder", payload
                ),
                f"pulse/{self.config.hostname}/assistant/earmuffs/state": self._handle_overlay_earmuffs_state,
            }
            server_config = OverlayServerConfig(
                bind_address=self.overlay_config.bind_address,
                port=self.overlay_config.port,
                allowed_origins=self.overlay_config.allowed_origins,
                clock_24h=self.overlay_config.clock_24h,
                clock_date_format=self.overlay_config.clock_date_format,
                stop_endpoint=self._overlay_stop_endpoint,
                info_endpoint=self._overlay_info_endpoint,
                sleep_wake_endpoint=self._overlay_sleep_wake_endpoint,
                auth_token=self.overlay_config.auth_token,
            )
            self._overlay_http = OverlayHttpServer(
                state=self.overlay_state,
                theme=self._overlay_theme,
                config=server_config,
                logger=self.log,
                on_state_change=self._handle_overlay_change,
                on_stop_request=self._handle_overlay_stop_request,
                on_snooze_request=self._handle_overlay_snooze_request,
                on_dismiss_alarm=self._handle_overlay_dismiss_alarm_request,
                on_delete_alarm=self._handle_overlay_delete_alarm_request,
                on_pause_alarm=self._handle_overlay_pause_alarm_request,
                on_resume_alarm=self._handle_overlay_resume_alarm_request,
                on_pause_day=self._handle_overlay_pause_day_request,
                on_resume_day=self._handle_overlay_resume_day_request,
                on_enable_day=self._handle_overlay_enable_day_request,
                on_disable_day=self._handle_overlay_disable_day_request,
                on_complete_reminder=self._handle_overlay_complete_reminder_request,
                on_delay_reminder=self._handle_overlay_delay_reminder_request,
                on_delete_reminder=self._handle_overlay_delete_reminder_request,
                on_toggle_earmuffs=self._handle_overlay_toggle_earmuffs_request,
                on_trigger_update=self._handle_overlay_trigger_update_request,
                on_set_volume=self._handle_overlay_volume_request,
                on_set_brightness=self._handle_overlay_brightness_request,
                get_device_levels=self._collect_device_control_snapshot,
                on_set_theme=self._handle_overlay_set_theme,
                on_set_font=self._handle_overlay_set_font,
                on_set_clock_font=self._handle_overlay_set_clock_font,
                on_set_brightness_target=self._handle_overlay_set_brightness_target,
                on_go_home=self._handle_overlay_go_home,
                on_reboot=self._handle_overlay_reboot,
                on_media_control=self._handle_overlay_media_control,
            )

    def log(self, message: str) -> None:
        log(message)

    def _build_origin(self) -> dict[str, Any]:
        origin: dict[str, Any] = {
            "name": "PulseOS",
            "support_url": "https://github.com/weirdtangent/pulse-os",
        }
        if self.config.sw_version:
            origin["sw"] = self.config.sw_version
        return origin

    def start_telemetry(self) -> None:
        with self._telemetry_lock:
            if self._telemetry_thread and self._telemetry_thread.is_alive():
                return
            self._telemetry_stop_event.clear()
            thread = threading.Thread(target=self._telemetry_loop, name="pulse-telemetry", daemon=True)
            self._telemetry_thread = thread
            thread.start()

    def stop_telemetry(self) -> None:
        with self._telemetry_lock:
            if not self._telemetry_thread:
                return
            self._telemetry_stop_event.set()
            self._telemetry_thread.join(timeout=self.config.telemetry_interval_seconds * 2)
            self._telemetry_thread = None

    def start_ticker(self) -> None:
        if not self._stock_ticker or not self.overlay_state:
            return
        with self._ticker_lock:
            if self._ticker_thread and self._ticker_thread.is_alive():
                return
            self._ticker_stop_event.clear()
            thread = threading.Thread(target=self._ticker_loop, name="pulse-ticker", daemon=True)
            self._ticker_thread = thread
            thread.start()

    def stop_ticker(self) -> None:
        # Only signal + join here. The worker owns its httpx client and closes it in its
        # own finally, so we never close the client from another thread mid-fetch.
        with self._ticker_lock:
            if not self._ticker_thread:
                return
            self._ticker_stop_event.set()
            self._ticker_thread.join(timeout=self.overlay_config.ticker_interval)
            self._ticker_thread = None

    def _resolve_weather_alert_sound(self) -> Path | None:
        """Resolve PULSE_SOUND_WEATHER_ALERT to a file, once, at startup.

        Resolved with no `kind` filter on purpose: an alert wants attention, so the
        alarm-family sounds are as valid a choice here as the notification ones, and a
        path to a custom .wav/.ogg works too. Resolving now rather than per-alert means a
        typo shows up in the journal at boot instead of during a tornado warning.
        """
        sound_id = self.overlay_config.weather_alerts_sound_id
        try:
            sounds_dir = os.environ.get("PULSE_SOUNDS_DIR")
            library = SoundLibrary(custom_dir=Path(sounds_dir).expanduser() if sounds_dir else None)
            info = library.resolve_sound(sound_id)
        except Exception as exc:  # nosec B110 - a bad sound must not stop the alerts themselves
            self.log(f"weather-alerts: sound lookup failed for '{sound_id}': {exc}")
            return None
        if not info:
            self.log(f"weather-alerts: sound '{sound_id}' not found — alerts will be silent")
            return None
        self.log(f"weather-alerts: new alerts will play '{info.label}'")
        return info.path

    def _play_weather_alert_sound(self) -> None:
        """Chime once for a newly-arrived alert, off the poll thread.

        Not gated on earmuffs: that switch turns the microphone/LLM listening off, it is
        not a mute, and the other overlay sounds don't check it either.
        """
        path = self._weather_alert_sound_path
        if not path:
            return
        threading.Thread(
            target=audio.play_sound,
            args=(path,),
            name="pulse-weather-alert-sound",
            daemon=True,
        ).start()

    def start_weather_alerts(self) -> None:
        if not self._weather_alert_client or not self.overlay_state:
            return
        with self._weather_alerts_lock:
            if self._weather_alerts_thread and self._weather_alerts_thread.is_alive():
                return
            self._weather_alerts_stop_event.clear()
            thread = threading.Thread(target=self._weather_alerts_loop, name="pulse-weather-alerts", daemon=True)
            self._weather_alerts_thread = thread
            thread.start()

    def stop_weather_alerts(self) -> None:
        # Signal + join only; the worker owns its httpx client and closes it in its own
        # finally, so the client is never closed from another thread mid-fetch.
        with self._weather_alerts_lock:
            if not self._weather_alerts_thread:
                return
            self._weather_alerts_stop_event.set()
            self._weather_alerts_thread.join(timeout=self.overlay_config.weather_alerts_interval)
            self._weather_alerts_thread = None

    def _weather_alerts_loop(self) -> None:
        client = self._weather_alert_client
        state = self.overlay_state
        if not client or not state:
            return
        previous_ids: set[str] = set()
        # The first poll can't distinguish "just issued" from "already running when this
        # kiosk booted", so it never chimes — a display restarted mid-storm would otherwise
        # announce a warning everyone has been looking at for two days.
        first_poll = True
        try:
            while not self._weather_alerts_stop_event.is_set():
                try:
                    alerts = client.fetch()
                    payload = [alert.as_dict() for alert in alerts]
                    current_ids = {alert.id for alert in alerts}
                    arrived = [alert for alert in alerts if alert.id not in previous_ids]
                    for alert in arrived:
                        self.log(f"weather-alerts: {alert.event} ({alert.severity}) from {alert.sender}")
                    if arrived and not first_poll:
                        # One chime per poll, not per alert: a squall line can issue three
                        # products at once and three overlapping chimes is just noise.
                        self._play_weather_alert_sound()
                    if previous_ids - current_ids:
                        self.log(f"weather-alerts: {len(previous_ids - current_ids)} alert(s) cleared")
                    previous_ids = current_ids
                    first_poll = False
                    change = state.set_weather_alerts(
                        payload,
                        banner_minutes=self.overlay_config.weather_alerts_banner_minutes,
                    )
                    # set_weather_alerts bumps only when the alert set or a banner window
                    # changes, so a reissued-but-identical alert doesn't reload the photo
                    # card every poll.
                    if change.changed:
                        self._emit_overlay_refresh(change.version, change.reason)
                except Exception as exc:  # nosec B110 - never let a fetch error kill the loop
                    self.log(f"weather-alerts: poll loop error: {exc}")
                if self._weather_alerts_stop_event.wait(self.overlay_config.weather_alerts_interval):
                    break
        finally:
            client.close()

    def start_outdoor_weather(self) -> None:
        if not self._outdoor_weather_client or not self.overlay_state:
            return
        with self._outdoor_weather_lock:
            if self._outdoor_weather_thread and self._outdoor_weather_thread.is_alive():
                return
            self._outdoor_weather_stop_event.clear()
            thread = threading.Thread(target=self._outdoor_weather_loop, name="pulse-outdoor-weather", daemon=True)
            self._outdoor_weather_thread = thread
            thread.start()

    def stop_outdoor_weather(self) -> None:
        # Signal + join only; the worker closes its own httpx client, as with the alerts.
        with self._outdoor_weather_lock:
            if not self._outdoor_weather_thread:
                return
            self._outdoor_weather_stop_event.set()
            self._outdoor_weather_thread.join(timeout=15)
            self._outdoor_weather_thread = None

    def _outdoor_weather_loop(self) -> None:
        client = self._outdoor_weather_client
        state = self.overlay_state
        if not client or not state:
            return
        interval = (
            self.overlay_config.outdoor_weather_sensor_interval
            if client.uses_local_source
            else self.overlay_config.outdoor_weather_interval
        )
        try:
            while not self._outdoor_weather_stop_event.is_set():
                try:
                    change = state.set_outdoor_weather(client.fetch())
                    # Bumps only when the rendered text changes, so a steady 44°F doesn't
                    # reload the photo card every poll.
                    if change.changed:
                        self._emit_overlay_refresh(change.version, change.reason)
                except Exception as exc:  # nosec B110 - never let a fetch error kill the loop
                    self.log(f"outdoor-weather: poll loop error: {exc}")
                if self._outdoor_weather_stop_event.wait(interval):
                    break
        finally:
            client.close()

    def start_network_monitor(self) -> None:
        if not self.overlay_state or not self.overlay_config.network_pill:
            return
        with self._network_lock:
            if self._network_thread and self._network_thread.is_alive():
                return
            self._network_stop_event.clear()
            thread = threading.Thread(target=self._network_loop, name="pulse-network", daemon=True)
            self._network_thread = thread
            thread.start()

    def stop_network_monitor(self) -> None:
        with self._network_lock:
            if not self._network_thread:
                return
            self._network_stop_event.set()
            self._network_thread.join(timeout=self.overlay_config.network_interval)
            self._network_thread = None

    def _network_loop(self) -> None:
        state = self.overlay_state
        if not state:
            return
        last_logged = ""
        while not self._network_stop_event.is_set():
            try:
                status = check_network()
                change = state.update_network(status_payload(status))
                # Logged only on a transition, and only for the states worth a journal
                # line: a healthy link that stays healthy must not write a line every
                # poll, or the pill becomes the noisiest thing in the log.
                if status.wifi_present and not status.wifi_up:
                    current = "wifi-down"
                elif status.ethernet == "down":
                    current = "ethernet-down"
                elif status.wifi_bars is not None and status.wifi_bars <= 1:
                    current = f"wifi-weak:{status.wifi_dbm}"
                else:
                    current = ""
                if current != last_logged:
                    if current.startswith("wifi-weak"):
                        self.log(f"network: weak WiFi signal ({status.wifi_dbm} dBm on {status.wifi_interface})")
                    elif current == "wifi-down":
                        self.log(f"network: WiFi is down ({status.wifi_interface})")
                    elif current == "ethernet-down":
                        self.log(f"network: Ethernet cable connected but has no IP ({status.ethernet_interface})")
                    elif last_logged:
                        self.log("network: connectivity recovered")
                    last_logged = current
                if change.changed:
                    self._emit_overlay_refresh(change.version, change.reason)
            except Exception as exc:  # nosec B110 - never let a probe error kill the loop
                self.log(f"network: check failed: {exc}")
            if self._network_stop_event.wait(self.overlay_config.network_interval):
                break

    def start_speaker_monitor(self) -> None:
        if not self.overlay_state or not self.overlay_config.speaker_alert:
            return
        with self._speaker_lock:
            if self._speaker_thread and self._speaker_thread.is_alive():
                return
            self._speaker_stop_event.clear()
            thread = threading.Thread(target=self._speaker_loop, name="pulse-speaker", daemon=True)
            self._speaker_thread = thread
            thread.start()

    def stop_speaker_monitor(self) -> None:
        with self._speaker_lock:
            if not self._speaker_thread:
                return
            self._speaker_stop_event.set()
            self._speaker_thread.join(timeout=self.overlay_config.speaker_interval)
            self._speaker_thread = None

    # A single bad read must not raise the badge. BlueZ briefly reports a speaker as
    # disconnected while it renegotiates A2DP (and during the ~15s bt-autoconnect
    # window after a reboot), so requiring two consecutive offline reads costs one
    # extra poll of latency and buys immunity to that flapping. Recovery is not
    # debounced — the moment the speaker answers, the badge goes away.
    _SPEAKER_OFFLINE_STREAK_TO_ALERT = 2

    def _speaker_loop(self) -> None:
        state = self.overlay_state
        if not state:
            return
        config = SpeakerConfig(
            bt_autoconnect=self.overlay_config.bt_autoconnect,
            bt_mac=self.overlay_config.bt_mac,
            wired_sink=self.overlay_config.speaker_sink,
        )
        try:
            while not self._speaker_stop_event.is_set():
                try:
                    status = check_speaker(config)
                    if status is None or not status.offline:
                        # Reachable, unconfigured, or the check couldn't run — in all
                        # three cases we have nothing to tell anyone.
                        self._speaker_offline_streak = 0
                        change = state.update_speaker_offline(None)
                    else:
                        self._speaker_offline_streak += 1
                        if self._speaker_offline_streak < self._SPEAKER_OFFLINE_STREAK_TO_ALERT:
                            change = None
                        else:
                            if self._speaker_offline_streak == self._SPEAKER_OFFLINE_STREAK_TO_ALERT:
                                self.log(f"speaker: {status.kind} speaker '{status.name}' is not connected")
                            change = state.update_speaker_offline({"name": status.name, "kind": status.kind})
                    if change and change.changed:
                        self._emit_overlay_refresh(change.version, change.reason)
                except Exception as exc:  # nosec B110 - never let a probe error kill the loop
                    self.log(f"speaker: check failed: {exc}")
                if self._speaker_stop_event.wait(self.overlay_config.speaker_interval):
                    break
        finally:
            self._speaker_offline_streak = 0

    def _ticker_loop(self) -> None:
        ticker = self._stock_ticker
        state = self.overlay_state
        if not ticker or not state:
            return
        mode = self.overlay_config.ticker_hours
        try:
            while not self._ticker_stop_event.is_set():
                # Baseline the session on the wall clock, so a fetch error still paces the
                # loop correctly instead of assuming the market is open; a successful fetch
                # refines it from the live quotes below.
                phase = us_market_phase()
                try:
                    quotes = ticker.fetch()
                    payload = [quote.as_dict() for quote in quotes]
                    # Derive the current US session from the freshest quotes (Yahoo's
                    # marketState honors holidays/half-days) and hide the bar entirely when
                    # the configured hours mode says it shouldn't show — pushing an empty
                    # ticker reclaims the strip rather than freezing a stale bar. The cache
                    # inside StockTicker keeps last-good quotes warm, so the bar repopulates
                    # the instant it becomes visible again.
                    phase = us_market_phase(payload)
                    # Mark quotes the cache has been carrying for too long, so a provider
                    # that has quietly stopped answering shows up on the bar instead of
                    # looking like a market that stopped moving.
                    annotate_staleness(
                        payload,
                        stale_after=self.overlay_config.ticker_stale_after,
                        phase=phase,
                    )
                    visible = ticker_visible(mode, phase)
                    change = state.set_ticker(payload if visible else [])
                    # set_ticker bumps the version only when the symbol set changes — the bar
                    # first populating after boot, or flipping visible<->hidden here — so this
                    # emit moves the refresh sensor and the photo-card refetches, instead of
                    # re-publishing the same version (which the card ignores). Price-only
                    # updates while visible don't bump/emit.
                    if change.changed:
                        self._emit_overlay_refresh(change.version, change.reason)
                except Exception as exc:  # nosec B110 - never let a fetch error kill the loop
                    self.log(f"ticker: fetch loop error: {exc}")
                # Poll fast while any US session (pre/regular/post) is active, slow when fully
                # closed — keeping last-good quotes warm for the next open. Non-US symbols
                # also refresh on the closed cadence; see PULSE_TICKER_INTERVAL_CLOSED.
                interval = (
                    self.overlay_config.ticker_interval
                    if phase != "closed"
                    else self.overlay_config.ticker_interval_closed
                )
                if self._ticker_stop_event.wait(interval):
                    break
        finally:
            ticker.close()

    def _start_watchdog(self) -> None:
        if self._watchdog_thread and self._watchdog_thread.is_alive():
            return
        self._watchdog_stop_event.clear()
        thread = threading.Thread(target=self._watchdog_loop, name="pulse-watchdog", daemon=True)
        self._watchdog_thread = thread
        thread.start()

    def _stop_watchdog(self) -> None:
        if not self._watchdog_thread:
            return
        self._watchdog_stop_event.set()
        self._watchdog_thread.join(timeout=10)
        self._watchdog_thread = None

    def _telemetry_loop(self) -> None:
        interval = self.config.telemetry_interval_seconds
        # Prime CPU percent measurement
        try:
            psutil.cpu_percent(interval=None)
        except Exception:  # nosec B110 - parsing external data
            pass

        while not self._telemetry_stop_event.is_set():
            try:
                metrics = self._collect_telemetry_metrics()
                self._publish_telemetry(metrics)
            except Exception as exc:
                self.log(f"telemetry: failed to publish metrics: {exc}")
            if self._telemetry_stop_event.wait(interval):
                break

    def _watchdog_loop(self) -> None:
        grace_seconds = 180
        min_interval_seconds = 900
        check_interval = 60
        assistant_grace_seconds = 90
        assistant_restart_min_interval = 120
        from pulse.systemd_notify import watchdog as sd_watchdog

        while not self._watchdog_stop_event.wait(check_interval):
            sd_watchdog()
            now = time.monotonic()

            # Check assistant health: restart service if heartbeat is stale
            assistant_silence = now - self._last_assistant_heartbeat
            if assistant_silence >= assistant_grace_seconds:
                if now - self._last_assistant_restart_attempt >= assistant_restart_min_interval:
                    self._last_assistant_restart_attempt = now
                    self.log(
                        f"watchdog: assistant heartbeat missing for {int(assistant_silence)}s; "
                        "restarting pulse-assistant.service"
                    )
                    try:
                        subprocess.run(  # nosec B603 - hardcoded command array
                            ["sudo", "systemctl", "restart", "pulse-assistant.service"],
                            check=True,
                            timeout=30,
                        )
                    except Exception as exc:  # noqa: BLE001
                        self.log(f"watchdog: assistant restart failed: {exc}")

            # Check Home Assistant reachability: reload the dashboard when HA returns
            self._check_ha_recovery(now)

            # Check own MQTT connectivity: reboot if broker unreachable
            offline_seconds = now - self._last_mqtt_ok
            if offline_seconds < grace_seconds:
                continue
            if now - self._last_reboot_attempt < min_interval_seconds:
                continue
            if not self.reboot_lock.acquire(blocking=False):
                continue
            self._last_reboot_attempt = now
            try:
                self.log(f"watchdog: MQTT offline for {int(offline_seconds)}s; requesting safe reboot")
                subprocess.run(self._safe_reboot_command("mqtt-watchdog"), check=True)  # nosec B603 - hardcoded command array
            except Exception as exc:  # noqa: BLE001
                self.log(f"watchdog: reboot attempt failed: {exc}")
            finally:
                self.reboot_lock.release()

    def _recovery_probe_target(self) -> tuple[str, dict[str, str]] | None:
        """Return (url, headers) to poll for reachability, or None if we cannot.

        Prefers HA's authenticated /api/ health endpoint, which only answers once
        core is actually up. Falls back to an unauthenticated GET of PULSE_URL --
        the page the kiosk actually displays -- because HOME_ASSISTANT_TOKEN ships
        empty in pulse.conf.sample and is only needed for Assist and now-playing.
        Without that fallback this whole feature silently does nothing for anyone
        running a plain dashboard kiosk, which is the common case.

        The fallback is slightly less precise: HA's frontend returns 200 a little
        before core can serve a dashboard. HA_RECOVERY_SETTLE_SECONDS covers that.
        """
        if self.config.ha_base_url and self.config.ha_token:
            return (
                f"{self.config.ha_base_url.rstrip('/')}/api/",
                {"Authorization": f"Bearer {self.config.ha_token}", "Accept": "application/json"},
            )
        target = self.config.pulse_url or self.config.ha_base_url
        if not target:
            return None
        return (target, {})

    def _probe_home_assistant(self) -> bool:
        """Return True if the kiosk's page source is answering."""
        probe = self._recovery_probe_target()
        if probe is None:
            return False
        url, headers = probe
        request = urllib.request.Request(url, headers=headers)
        open_kwargs: dict[str, Any] = {"timeout": HA_RECOVERY_PROBE_TIMEOUT_SECONDS}
        if self._ha_ssl_context is not None:
            open_kwargs["context"] = self._ha_ssl_context
        try:
            with urllib.request.urlopen(request, **open_kwargs) as response:  # type: ignore[arg-type]  # nosec B310 - timeout in kwargs
                return 200 <= int(getattr(response, "status", 0)) < 300
        except Exception:  # noqa: BLE001 - any failure means "not reachable"
            return False

    def _check_ha_recovery(self, now: float) -> None:
        """Send the kiosk home once Home Assistant comes back after an outage.

        A Home Assistant restart leaves the kiosk browser sitting on a stale or
        errored dashboard; the page does not recover on its own and has to be
        reloaded by hand. This watches for an unreachable -> reachable transition
        and then issues the same hard reload the HOME command performs.

        Deliberately conservative, because a spurious reload is user-visible:
          * the outage must last HA_RECOVERY_MIN_OUTAGE_SECONDS, so a single failed
            probe or a brief network blip does not trigger a reload;
          * after HA answers again we wait HA_RECOVERY_SETTLE_SECONDS before
            reloading, because /api/ starts answering before the frontend is ready
            to serve the dashboard -- reloading too early just re-strands the kiosk;
          * at most one reload per HA_RECOVERY_MIN_INTERVAL_SECONDS, so a flapping
            HA cannot put the kiosk into a reload loop.
        """
        if self._recovery_probe_target() is None:
            return

        if not self._probe_home_assistant():
            if self._ha_unreachable_since is None:
                self._ha_unreachable_since = now
            # A fresh outage cancels any reload still waiting to settle.
            self._ha_pending_home_since = None
            return

        # Reachable. First success after an outage only starts the settle timer.
        if self._ha_unreachable_since is not None:
            outage = now - self._ha_unreachable_since
            self._ha_unreachable_since = None
            if outage >= HA_RECOVERY_MIN_OUTAGE_SECONDS:
                self._ha_pending_home_since = now
                self._ha_pending_outage = outage
                self.log(f"watchdog: Home Assistant reachable again after {int(outage)}s; will reload shortly")
            return

        if self._ha_pending_home_since is None:
            return
        if now - self._ha_pending_home_since < HA_RECOVERY_SETTLE_SECONDS:
            return

        outage = self._ha_pending_outage
        self._ha_pending_home_since = None
        self._ha_pending_outage = 0.0
        if (
            self._last_ha_recovery_home is not None
            and now - self._last_ha_recovery_home < HA_RECOVERY_MIN_INTERVAL_SECONDS
        ):
            self.log("watchdog: skipping HA-recovery reload, one was issued recently")
            return
        self._last_ha_recovery_home = now
        # Restore whatever the kiosk was showing rather than forcing PULSE_URL:
        # a display driven elsewhere by kiosk/url/set (a camera view, a status
        # page) must not be silently snapped back home by an unrelated outage.
        target = self._last_navigated_url or self.config.pulse_url
        if not target:
            self.log("watchdog: HA recovered but there is no URL to reload")
            return
        self.log(f"watchdog: Home Assistant was unreachable for {int(outage)}s; reloading {target}")
        self.reload_url(target)

    def _collect_telemetry_metrics(self) -> dict[str, int | float | str]:
        metrics: dict[str, int | float | str] = {}
        now = time.time()
        uptime_seconds = max(0, int(now - psutil.boot_time()))
        metrics["uptime_hours"] = uptime_seconds / 3600

        cpu_percent = psutil.cpu_percent(interval=None)
        metrics["cpu_usage"] = round(cpu_percent, 1)

        mem = psutil.virtual_memory()
        metrics["memory_usage"] = round(mem.percent, 1)

        disk = psutil.disk_usage("/")
        metrics["disk_percent"] = round(disk.percent, 1)

        cpu_temp = self._read_cpu_temperature()
        if cpu_temp is not None:
            metrics["cpu_temperature"] = round(cpu_temp, 1)

        load1, load5, load15 = os.getloadavg()
        metrics["load_avg_1m"] = round(load1, 2)
        metrics["load_avg_5m"] = round(load5, 2)
        metrics["load_avg_15m"] = round(load15, 2)

        # Get current audio volume
        volume = self._get_current_volume()
        if volume is not None:
            metrics["volume"] = volume

        # Get current screen brightness
        if self._brightness_supported:
            brightness = self._get_current_brightness()
            if brightness is not None:
                metrics["brightness"] = brightness

        now_playing, now_playing_state, now_playing_image = self._collect_now_playing_text()
        metrics["now_playing"] = now_playing
        metrics["playback_state"] = self._playback_state(now_playing, now_playing_state)

        if self.overlay_state:
            change = self.overlay_state.update_now_playing(
                now_playing,
                state=now_playing_state,
                image=now_playing_image,
            )
            self._handle_overlay_change(change)

        return metrics

    def _get_current_volume(self) -> int | None:
        """Get current volume percentage from audio sink."""
        return audio.get_current_volume()

    def _get_current_brightness(self) -> int | None:
        """Get current screen brightness percentage."""
        return display.get_current_brightness()

    def _collect_device_control_snapshot(self) -> dict[str, Any]:
        volume = self._get_current_volume()
        brightness = self._get_current_brightness() if self._brightness_supported else None
        return {
            "volume": volume,
            "volume_supported": True,
            "brightness": brightness,
            "brightness_supported": self._brightness_supported,
            # Everything below already exists as a Home Assistant entity; the card just had
            # no on-screen equivalent, which is backwards for a touchscreen on a wall.
            "day_brightness": self._day_brightness,
            "night_brightness": self._night_brightness,
            "themes": [theme_label(name) for name in theme_names()],
            "theme": theme_label(self._overlay_theme_name),
            "fonts": list(self._font_options),
            "font": self._overlay_font_override or OVERLAY_FONT_DEFAULT_OPTION,
            "clock_fonts": [OVERLAY_CLOCK_FONT_DEFAULT_OPTION, *self._font_options[1:]],
            "clock_font": self._overlay_clock_font_override or OVERLAY_CLOCK_FONT_DEFAULT_OPTION,
            "home_supported": bool(self.config.pulse_url),
            "reboot_supported": True,
        }

    def _handle_overlay_set_theme(self, choice: str) -> bool:
        """Reuse the MQTT theme handler so the display and Home Assistant can't diverge."""
        if not is_known_theme(choice):
            self.log(f"overlay-theme: '{choice}' is not a known theme")
            return False
        self.handle_overlay_theme(choice.encode())
        return True

    def _handle_overlay_set_clock_font(self, choice: str) -> bool:
        if choice != OVERLAY_CLOCK_FONT_DEFAULT_OPTION and choice not in self._font_option_set:
            self.log(f"overlay-clock-font: '{choice}' is not an available font")
            return False
        self.handle_overlay_clock_font(choice.encode())
        return True

    def _handle_overlay_set_font(self, choice: str) -> bool:
        """Reuse the MQTT font handler so the display and Home Assistant can't diverge."""
        if choice != OVERLAY_FONT_DEFAULT_OPTION and choice not in self._font_option_set:
            self.log(f"overlay-font: '{choice}' is not an available font")
            return False
        self.handle_overlay_font(choice.encode())
        return True

    def _handle_overlay_set_brightness_target(self, kind: str, value: int) -> bool:
        payload = str(value).encode()
        if kind == "day":
            self.handle_day_brightness(payload)
        else:
            self.handle_night_brightness(payload)
        return True

    def _handle_overlay_go_home(self) -> bool:
        self.handle_home()
        return True

    def _handle_overlay_reboot(self) -> bool:
        self.log("reboot: requested from the device controls card")
        self.handle_reboot()
        return True

    def _playback_state(self, text: str, ha_state: str) -> str:
        if not text:
            return "idle"
        # A sensor entity's state IS the now-playing text; it has no paused state to report.
        if (self.config.media_player_entity or "").startswith("sensor.") or ha_state in PLAYING_STATES:
            return "playing"
        return "paused"

    def _collect_now_playing_text(self) -> tuple[str, str, str]:
        """Return (display_text, ha_state, image_data_uri) for the media player."""
        if not self.config.media_player_entity or not self.config.ha_base_url or not self.config.ha_token:
            return "", "", ""
        payload = self._fetch_media_player_state()
        if payload is None:
            return "", "", ""
        text = self._format_now_playing(payload)
        ha_state = str(payload.get("state") or "").lower()
        # Snapcast players report "idle" when paused — treat as paused if
        # media metadata is still present so the now-playing card stays visible.
        if ha_state == "idle" and text:
            ha_state = "paused"
        # Only re-fetch image when the track changes (or previous fetch failed)
        if text and (text != self._last_now_playing_art_key or not self._last_now_playing_art):
            self._last_now_playing_art_key = text
            self._last_now_playing_art = self._extract_now_playing_image(payload)
        elif not text:
            self._last_now_playing_art_key = ""
            self._last_now_playing_art = ""
        return text, ha_state, self._last_now_playing_art

    def _build_ha_ssl_context(self) -> ssl.SSLContext | None:
        base_url = self.config.ha_base_url.lower()
        if not base_url.startswith("https"):
            return None
        if self.config.ha_verify_ssl:
            return ssl.create_default_context()
        return ssl._create_unverified_context()  # nosec B323 - user config

    def _fetch_media_player_state(self) -> dict[str, Any] | None:
        entity = self.config.media_player_entity
        if not entity:
            return None
        url = f"{self.config.ha_base_url.rstrip('/')}/api/states/{entity}"
        request = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {self.config.ha_token}",
                "Accept": "application/json",
            },
        )
        open_kwargs: dict[str, Any] = {"timeout": 6}
        if self._ha_ssl_context is not None:
            open_kwargs["context"] = self._ha_ssl_context
        try:
            with urllib.request.urlopen(request, **open_kwargs) as response:  # type: ignore[arg-type]  # nosec B310 - timeout in kwargs
                data = response.read()
        except urllib.error.HTTPError as exc:
            self._log_now_playing_error(f"now-playing: HA returned {exc.code} for {entity}: {exc.reason}")
            return None
        except urllib.error.URLError as exc:
            self._log_now_playing_error(f"now-playing: HA connection error: {exc}")
            return None
        except Exception as exc:
            self._log_now_playing_error(f"now-playing: unexpected error: {exc}")
            return None
        try:
            return json.loads(data.decode("utf-8"))
        except json.JSONDecodeError:
            self._log_now_playing_error("now-playing: invalid JSON response from HA")
            return None

    def _log_now_playing_error(self, message: str) -> None:
        now = time.monotonic()
        if now - self._last_now_playing_error < 60:
            return
        self._last_now_playing_error = now
        self.log(message)

    def _handle_overlay_change(self, change: OverlayChange) -> None:
        if not self.overlay_state or not change.changed:
            return
        self._emit_overlay_refresh(change.version, change.reason)

    def _emit_overlay_refresh(self, version: int, reason: str, *, client: mqtt.Client | None = None) -> None:
        payload = json.dumps(
            {
                "version": version,
                "reason": reason,
                "ts": int(time.time()),
            }
        )
        self._safe_publish(client, self.config.topics.overlay_refresh, payload, qos=0, retain=False)

    def _theme_font_stack(self) -> str:
        """The active theme's font stack -- the base every pick sits in front of."""
        return _with_generic_fallback(theme_font_stack(self._overlay_theme_name))

    def _resolve_font_stack(self, override: str | None = _UNSET) -> str:  # type: ignore[assignment]
        """Build a CSS stack: the chosen face first, then the configured default behind it.

        The default always stays on the tail so a face missing its glyphs (or missing
        entirely) still lands somewhere sensible rather than on the browser's generic.
        """
        chosen = self._overlay_font_override if override is _UNSET else override
        base_stack = self._default_font_stack or DEFAULT_FONT_STACK
        if chosen:
            quoted = _quote_font_name(chosen)
            if quoted:
                return f"{quoted}, {base_stack}" if base_stack else quoted
        return base_stack or DEFAULT_FONT_STACK

    def _resolve_clock_font_stack(self) -> str:
        """The clock's stack, or "" to let the theme (then the overlay font) decide."""
        if not self._overlay_clock_font_override:
            return ""
        return self._resolve_font_stack(self._overlay_clock_font_override)

    def _build_overlay_theme(self, font_stack: str) -> OverlayTheme:
        """Single construction site for OverlayTheme.

        It used to be built in two places — once at startup and again whenever the font
        changed — which meant every new theme field had to be added twice or a font change
        would silently reset it to the dataclass default. That is exactly what happened to
        the weather-alert fields.
        """
        return OverlayTheme(
            name=self._overlay_theme_name,
            accent_color=self.overlay_config.accent_color,
            show_notification_bar=self.overlay_config.show_notification_bar,
            font_family=font_stack,
            clock_font_family=self._resolve_clock_font_stack(),
            show_ticker=self.overlay_config.ticker_enabled,
            ticker_scroll_speed=self.overlay_config.ticker_speed,
            ticker_emoji=self.overlay_config.ticker_emoji,
            ticker_label_mode=self.overlay_config.ticker_label_mode,
            weather_alert_banner_minutes=self.overlay_config.weather_alerts_banner_minutes,
            weather_alert_rotate_seconds=self.overlay_config.weather_alerts_rotate_seconds,
            sleep_start=self.overlay_config.sleep_start,
            sleep_end=self.overlay_config.sleep_end,
            sleep_wake_seconds=self.overlay_config.sleep_wake_seconds,
        )

    def _apply_overlay_theme_choice(self, reason: str) -> None:
        """Rebuild and republish the theme after the name changed.

        Unlike a font change this cannot short-circuit on "the stack is unchanged": a
        theme moves colours, radii and blur as well, and two themes can easily share a
        font. The whole point of themes being token sets is that this path never needs
        the kiosk to reload -- the refresh loop copies the new --overlay-* values across
        on its next poll.
        """
        self._default_font_stack = self._theme_font_stack()
        self._current_font_stack = self._resolve_font_stack()
        if not self.overlay_config.enabled:
            return
        self._overlay_theme = self._build_overlay_theme(self._current_font_stack)
        if self._overlay_http:
            self._overlay_http.theme = self._overlay_theme
        # A theme can rename the fonts behind "Theme default", so the picker's own list
        # is rebuilt here too -- otherwise it keeps offering the previous theme's face.
        self._refresh_font_options()
        if self.overlay_state:
            snapshot = self.overlay_state.snapshot()
            self._emit_overlay_refresh(snapshot.version, reason)

    def _apply_overlay_font_choice(self, reason: str) -> None:
        new_stack = self._resolve_font_stack()
        if new_stack == self._current_font_stack:
            return
        self._current_font_stack = new_stack
        if not self.overlay_config.enabled:
            return
        self._overlay_theme = self._build_overlay_theme(new_stack)
        if self._overlay_http:
            self._overlay_http.theme = self._overlay_theme
        if self.overlay_state:
            snapshot = self.overlay_state.snapshot()
            self._emit_overlay_refresh(snapshot.version, reason)

    def _publish_overlay_theme_state(self, client: mqtt.Client | None) -> None:
        self._safe_publish(
            client,
            self.config.topics.overlay_theme_state,
            theme_label(self._overlay_theme_name),
            qos=1,
            retain=True,
        )

    def _publish_overlay_font_state(self, client: mqtt.Client | None) -> None:
        state = self._overlay_font_override or OVERLAY_FONT_DEFAULT_OPTION
        self._safe_publish(
            client,
            self.config.topics.overlay_font_state,
            state,
            qos=1,
            retain=True,
        )

    def _refresh_font_options(self) -> None:
        fonts = [name for name in _detect_installed_fonts() if not _is_non_text_font(name)]
        # Only add the configured default's primary if it is actually installed. The shipped
        # default names "Inter", which is not on the Pi, so it appeared in the picker as a
        # selectable font that silently rendered as something else entirely.
        primary = _extract_primary_font(self._default_font_stack)
        if primary and any(primary.casefold() == name.casefold() for name in fonts):
            fonts.append(primary)
        dedup: dict[str, str] = {}
        for name in fonts:
            normalized = _normalize_font_name(name)
            if not normalized:
                continue
            dedup[normalized.casefold()] = normalized
        sorted_fonts = sorted(dedup.values(), key=str.casefold)
        self._font_option_set = set(sorted_fonts)
        self._font_options = (
            [OVERLAY_FONT_DEFAULT_OPTION, *sorted_fonts] if sorted_fonts else [OVERLAY_FONT_DEFAULT_OPTION]
        )

    def _handle_overlay_schedule_state(self, payload: bytes) -> None:
        if not self.overlay_state:
            return
        data = self._decode_json_bytes(payload)
        if not isinstance(data, dict):
            self.log("overlay: ignoring malformed schedules payload")
            return
        change = self.overlay_state.update_schedule_snapshot(data)
        # Also update now playing to ensure it's current when overlay refreshes
        now_playing, now_playing_state, now_playing_image = self._collect_now_playing_text()
        now_playing_change = self.overlay_state.update_now_playing(
            now_playing,
            state=now_playing_state,
            image=now_playing_image,
        )
        # Handle schedule change (always triggers refresh if changed)
        if change.changed:
            self._handle_overlay_change(change)
        # Handle now playing change separately (only if schedule didn't change)
        elif now_playing_change.changed:
            self._handle_overlay_change(now_playing_change)

    def _handle_overlay_active_event(self, event_type: str, payload: bytes) -> None:
        if not self.overlay_state:
            return
        data = self._decode_json_bytes(payload)
        change = self.overlay_state.update_active_event(event_type, data if isinstance(data, dict) else None)
        self._handle_overlay_change(change)

    def _handle_overlay_info_card(self, payload: bytes) -> None:
        if not self.overlay_state:
            return
        data = self._decode_json_bytes(payload)
        if not isinstance(data, dict):
            return
        if self._overlay_update_active and not self._is_update_info_card(data):
            self.log("overlay: ignoring info_card while update is in progress")
            return
        state = str(data.get("state") or "").lower()
        if state == "clear":
            change = self.overlay_state.update_info_card(None)
        else:
            card_payload: dict[str, Any] = {key: value for key, value in data.items() if key != "state" or value}
            card_payload["state"] = data.get("state")
            if "ts" not in card_payload or not card_payload["ts"]:
                card_payload["ts"] = time.time()
            change = self.overlay_state.update_info_card(card_payload)
        self._handle_overlay_change(change)

    def stop_overlay_server(self) -> None:
        if self._overlay_http:
            self._overlay_http.stop()

    def _handle_overlay_stop_request(self, event_id: str) -> None:
        payload = json.dumps({"action": "stop", "event_id": event_id})
        self._safe_publish(None, self.assistant_topics.command, payload, qos=1, retain=False)

    def _handle_overlay_snooze_request(self, event_id: str, minutes: int) -> None:
        payload = json.dumps({"action": "snooze", "event_id": event_id, "minutes": minutes})
        self._safe_publish(None, self.assistant_topics.command, payload, qos=1, retain=False)

    def _handle_overlay_dismiss_alarm_request(self, event_id: str) -> None:
        payload = json.dumps({"action": "dismiss_alarm", "event_id": event_id})
        self._safe_publish(None, self.assistant_topics.command, payload, qos=1, retain=False)
        # Optimistically clear the pre-alarm modal locally so the user gets immediate feedback;
        # the assistant will confirm via the active-alarm topic shortly.
        if self.overlay_state:
            change = self.overlay_state.update_active_event("alarm", None)
            self._handle_overlay_change(change)

    def _handle_overlay_delete_alarm_request(self, event_id: str) -> None:
        payload = json.dumps({"action": "delete_alarm", "event_id": event_id})
        self._safe_publish(None, self.assistant_topics.command, payload, qos=1, retain=False)
        if self.overlay_state:
            snapshot = self.overlay_state.snapshot()
            if not snapshot.alarms:
                change = self.overlay_state.update_info_card(None)
                self._handle_overlay_change(change)

    def _handle_overlay_pause_alarm_request(self, event_id: str) -> None:
        payload = json.dumps({"action": "pause_alarm", "event_id": event_id})
        self._safe_publish(None, self.assistant_topics.command, payload, qos=1, retain=False)

    def _handle_overlay_resume_alarm_request(self, event_id: str) -> None:
        payload = json.dumps({"action": "resume_alarm", "event_id": event_id})
        self._safe_publish(None, self.assistant_topics.command, payload, qos=1, retain=False)

    def _handle_overlay_pause_day_request(self, date_str: str) -> None:
        payload = json.dumps({"action": "pause_day", "date": date_str})
        self._safe_publish(None, self.assistant_topics.command, payload, qos=1, retain=False)

    def _handle_overlay_resume_day_request(self, date_str: str) -> None:
        payload = json.dumps({"action": "resume_day", "date": date_str})
        self._safe_publish(None, self.assistant_topics.command, payload, qos=1, retain=False)

    def _handle_overlay_enable_day_request(self, date_str: str, alarm_id: str) -> None:
        payload = json.dumps({"action": "enable_day", "date": date_str, "alarm_id": alarm_id})
        self._safe_publish(None, self.assistant_topics.command, payload, qos=1, retain=False)

    def _handle_overlay_disable_day_request(self, date_str: str, alarm_id: str) -> None:
        payload = json.dumps({"action": "disable_day", "date": date_str, "alarm_id": alarm_id})
        self._safe_publish(None, self.assistant_topics.command, payload, qos=1, retain=False)

    def _handle_overlay_complete_reminder_request(self, event_id: str) -> None:
        payload = json.dumps({"action": "complete_reminder", "event_id": event_id})
        self._safe_publish(None, self.assistant_topics.command, payload, qos=1, retain=False)

    def _handle_overlay_delay_reminder_request(self, event_id: str, seconds: int) -> None:
        payload = json.dumps({"action": "delay_reminder", "event_id": event_id, "seconds": seconds})
        self._safe_publish(None, self.assistant_topics.command, payload, qos=1, retain=False)

    def _handle_overlay_delete_reminder_request(self, event_id: str) -> None:
        payload = json.dumps({"action": "delete_reminder", "event_id": event_id})
        self._safe_publish(None, self.assistant_topics.command, payload, qos=1, retain=False)

    def _handle_overlay_trigger_update_request(self) -> None:
        self.log("overlay: update requested via notification badge")
        self.handle_update()

    def _handle_overlay_volume_request(self, volume: int) -> bool:
        success = audio.set_volume(volume, play_feedback=self.config.volume_feedback_enabled, allow_zero=True)
        if success:
            sink = audio.find_audio_sink()
            self.log(f"volume: set to {volume}% on {sink or 'default sink'}")
            self._safe_publish(
                None,
                f"{self.config.topics.telemetry}/volume",
                str(volume),
                qos=0,
                retain=True,
            )
            return True
        self.log("volume: failed to set volume - no audio sink found")
        return False

    def _handle_overlay_brightness_request(self, brightness: int) -> bool:
        if not self._brightness_supported:
            self.log("brightness: unsupported (no backlight device available)")
            return False
        success = display.set_brightness(brightness)
        if success:
            device_path = display.find_backlight_device()
            self.log(f"brightness: set to {brightness}% on {device_path or 'default device'}")
            self._safe_publish(
                None,
                f"{self.config.topics.telemetry}/brightness",
                str(brightness),
                qos=0,
                retain=True,
            )
            return True
        self.log("brightness: failed to set brightness - no backlight device found")
        return False

    def _handle_overlay_toggle_earmuffs_request(self) -> None:
        earmuffs_topic = f"pulse/{self.config.hostname}/assistant/earmuffs/set"
        self.log(f"earmuffs: toggle requested, publishing to topic: {earmuffs_topic}")
        # Send toggle command - assistant will handle the actual state flip
        target_client = self._mqtt_client
        if not target_client:
            self.log("earmuffs: MQTT client not available, cannot publish toggle command")
            return
        with self._mqtt_publish_lock:
            result = target_client.publish(earmuffs_topic, payload="toggle", qos=1, retain=False)
        if result.rc == mqtt.MQTT_ERR_SUCCESS:
            self.log(f"earmuffs: successfully published toggle command to {earmuffs_topic} (mid={result.mid})")
        else:
            self.log(f"earmuffs: failed to publish toggle command to {earmuffs_topic} (rc={result.rc})")

    def _handle_overlay_earmuffs_state(self, payload: bytes) -> None:
        if not self.overlay_state:
            return
        try:
            state_str = payload.decode("utf-8").strip().lower()
            enabled = state_str in {"on", "true", "1", "yes", "enable", "enabled"}
            self.log(f"earmuffs: state update received - {state_str} (enabled={enabled})")
        except (UnicodeDecodeError, AttributeError) as exc:
            self.log(f"earmuffs: failed to decode state payload: {exc}")
            return
        change = self.overlay_state.update_earmuffs_enabled(enabled)
        if change.changed:
            self.log(f"earmuffs: overlay state updated to enabled={enabled}")
            self._handle_overlay_change(change)

    def _handle_overlay_media_control(self, service: str) -> None:
        entity = self.config.media_player_entity
        if not entity or not self.config.ha_base_url or not self.config.ha_token:
            self.log("media control: no media player entity configured")
            return
        url = f"{self.config.ha_base_url.rstrip('/')}/api/services/media_player/{service}"
        body = json.dumps({"entity_id": entity}).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=body,
            headers={
                "Authorization": f"Bearer {self.config.ha_token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        open_kwargs: dict[str, Any] = {"timeout": 6}
        if self._ha_ssl_context is not None:
            open_kwargs["context"] = self._ha_ssl_context
        try:
            with urllib.request.urlopen(request, **open_kwargs) as response:  # type: ignore[arg-type]  # nosec B310
                response.read()
            self.log(f"media control: sent {service} to {entity}")
        except Exception as exc:
            self.log(f"media control: failed to send {service} to {entity}: {exc}")
        # Refresh now-playing state after the action
        if self.overlay_state:
            time.sleep(1)
            now_playing, now_playing_state, now_playing_image = self._collect_now_playing_text()
            self.log(f"media control: after {service}, state={now_playing_state!r}, text={now_playing[:60]!r}")
            change = self.overlay_state.update_now_playing(
                now_playing,
                state=now_playing_state,
                image=now_playing_image,
            )
            self._handle_overlay_change(change)

    @staticmethod
    def _decode_json_bytes(payload: bytes) -> Any:
        try:
            return json.loads(payload.decode("utf-8"))
        except json.JSONDecodeError:
            return None

    @staticmethod
    def _format_now_playing(payload: dict[str, Any] | None) -> str:
        if not isinstance(payload, dict):
            return ""
        state = str(payload.get("state") or "").lower()
        entity_id = str(payload.get("entity_id") or "")
        attributes = payload.get("attributes") or {}

        def normalize(value: Any) -> str:
            if value is None:
                return ""
            if isinstance(value, str):
                return value.strip()
            return str(value).strip()

        if entity_id.startswith("sensor."):
            clean_state = normalize(payload.get("state"))
            if clean_state and clean_state not in {"unknown", "unavailable"}:
                return clean_state
            return ""

        if state not in {"playing", "on", "buffering", "paused", "idle"}:
            return ""

        title = (
            normalize(attributes.get("media_title"))
            or normalize(attributes.get("media_episode_title"))
            or normalize(attributes.get("media_album_name"))
            or normalize(attributes.get("media_content_id"))
        )
        artist = (
            normalize(attributes.get("media_artist"))
            or normalize(attributes.get("media_album_artist"))
            or normalize(attributes.get("media_series_title"))
            or normalize(attributes.get("app_name"))
        )

        if title and artist:
            return f"{artist} — {title}"
        return title or artist or ""

    def _extract_now_playing_image(self, payload: dict[str, Any] | None) -> str:
        """Return a base64 data URI for the current media image, or empty string."""
        if not isinstance(payload, dict):
            return ""
        attributes = payload.get("attributes") or {}
        entity_picture = (attributes.get("entity_picture") or "").strip()
        if not entity_picture:
            return ""
        # entity_picture may be a full URL or a relative HA path
        if entity_picture.startswith(("http://", "https://")):
            url = entity_picture
        else:
            base = self.config.ha_base_url.rstrip("/")
            url = f"{base}{entity_picture}"
        request = urllib.request.Request(url)
        # Add HA auth for relative paths (HA proxy endpoints need it)
        if not entity_picture.startswith(("http://", "https://")):
            request.add_header("Authorization", f"Bearer {self.config.ha_token}")
        open_kwargs: dict[str, Any] = {"timeout": 5}
        if self._ha_ssl_context is not None:
            open_kwargs["context"] = self._ha_ssl_context
        _ALLOWED_IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}
        _MAX_IMAGE_BYTES = 5 * 1024 * 1024  # 5 MB
        try:
            with urllib.request.urlopen(request, **open_kwargs) as resp:  # type: ignore[arg-type]  # nosec B310
                content_type = (resp.headers.get("Content-Type") or "image/jpeg").split(";")[0].strip()
                if content_type not in _ALLOWED_IMAGE_TYPES:
                    self.log(f"now-playing: unexpected image content-type: {content_type}")
                    return ""
                image_data = resp.read(_MAX_IMAGE_BYTES + 1)
                if len(image_data) > _MAX_IMAGE_BYTES:
                    self.log("now-playing: album art too large, skipping")
                    return ""
            encoded = base64.b64encode(image_data).decode("ascii")
            return f"data:{content_type};base64,{encoded}"
        except Exception as exc:
            self.log(f"now-playing: failed to fetch album art: {exc}")
            return ""

    @staticmethod
    def _read_cpu_temperature() -> float | None:
        try:
            temps = psutil.sensors_temperatures()
        except (NotImplementedError, AttributeError):
            temps = {}
        except Exception:
            temps = {}

        for key in ("cpu-thermal", "soc_thermal", "gpu", "coretemp", "arm"):
            entries = temps.get(key)
            if entries:
                current = entries[0].current
                if current is not None:
                    return float(current)

        candidate_paths = [
            "/sys/class/thermal/thermal_zone0/temp",
            "/sys/devices/virtual/thermal/thermal_zone0/temp",
        ]
        for path in candidate_paths:
            try:
                with open(path, encoding="utf-8") as handle:
                    raw = handle.read().strip()
                    value = float(raw) / (1000 if len(raw) > 3 else 1)
                    return value
            except (OSError, ValueError):
                continue
        return None

    def _publish_telemetry(self, metrics: dict[str, int | float | str]) -> None:
        base_topic = self.config.topics.telemetry
        for descriptor in TELEMETRY_SENSORS:
            value = metrics.get(descriptor.key)
            if value is None:
                continue
            topic = f"{base_topic}/{descriptor.key}"
            payload = self._format_metric_value(value, descriptor.precision)
            self._safe_publish(None, topic, payload, qos=0, retain=True)

    @staticmethod
    def _format_metric_value(value: int | float | str, precision: int | None) -> str:
        if isinstance(value, int | float) and precision is not None:
            format_str = f"{{:.{precision}f}}"
            return format_str.format(value)
        return str(value)

    @staticmethod
    def _calculate_update_interval_seconds(checks_per_day: int) -> float:
        checks = max(1, checks_per_day)
        interval_hours = max(1.0, 24 / checks)
        return interval_hours * 3600

    def _detect_local_version(self) -> str | None:
        # Always try git first to get the most current version (env var may be stale after git pull)
        try:
            result = subprocess.run(  # nosec B603 B607 - hardcoded command array
                ["git", "describe", "--tags", "--abbrev=0"],
                cwd=self.repo_dir,
                capture_output=True,
                text=True,
                timeout=5,
            )
            if result.returncode == 0:
                tag = result.stdout.strip()
                # Strip leading 'v' if present
                if tag:
                    return tag.lstrip("v")
        except (subprocess.SubprocessError, OSError):
            pass
        # Fall back to config sw_version if git detection failed
        return self.config.sw_version

    @staticmethod
    def _parse_version(value: str | None) -> Version | None:
        if not value:
            return None
        try:
            return Version(value.strip())
        except (InvalidVersion, AttributeError):
            return None

    def _remote_version_is_newer(self, remote: str | None, local: str | None) -> bool:
        remote_version = self._parse_version(remote)
        if remote_version is None:
            return False
        local_version = self._parse_version(local)
        if local_version is None:
            return True
        return remote_version > local_version

    def _fetch_remote_version(self) -> str | None:
        url = self.config.version_source_url
        try:
            request = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json"})
            with urllib.request.urlopen(request, timeout=10) as resp:  # nosec B310 - timeout in kwargs
                import json

                data = json.loads(resp.read().decode("utf-8", errors="ignore"))
                tag_name = data.get("tag_name", "")
                # Strip leading 'v' if present
                return tag_name.lstrip("v") if tag_name else None
        except urllib.error.URLError as exc:
            self.log(f"update-check: failed to fetch remote version from {url}: {exc}")
        except Exception as exc:
            self.log(f"update-check: unexpected error while fetching remote version: {exc}")
        return None

    def _publish_latest_version(self, version: str | None) -> None:
        """Publish the latest available version to the sensor topic."""
        topic = f"{self.config.topics.telemetry}/latest_version"
        payload = version if version else "unknown"
        self._safe_publish(None, topic, payload, qos=0, retain=True)
        self._publish_version_metadata()

    def _publish_version_metadata(self) -> None:
        """Publish combined version info for HA button attributes."""
        topic = f"{self.config.topics.telemetry}/version_meta"
        payload = json.dumps(
            {
                "installed_version": self.local_version or self.config.sw_version or "unknown",
                "latest_version": self.latest_remote_version or "unknown",
            }
        )
        self._safe_publish(None, topic, payload, qos=0, retain=True)

    def _set_update_availability(self, available: bool, *, force: bool = False) -> None:
        should_publish = force
        with self._update_state_lock:
            if force or self.update_available != available:
                self.update_available = available
                should_publish = True
        if should_publish:
            self.publish_update_button_availability(None, available)
            # Update overlay state if available
            if self.overlay_state:
                change = self.overlay_state.update_update_available(available)
                if change.changed:
                    self._emit_overlay_refresh(change.version, "update_availability")

    def _safe_publish(
        self,
        client: mqtt.Client | None,
        topic: str,
        payload: str,
        *,
        qos: int = 1,
        retain: bool = True,
    ) -> None:
        target_client = client or self._mqtt_client
        if not target_client:
            return
        with self._mqtt_publish_lock:
            result = target_client.publish(topic, payload=payload, qos=qos, retain=retain)
        if result.rc != mqtt.MQTT_ERR_SUCCESS:
            self.log(f"Failed to publish topic '{topic}' payload '{payload}' (rc={result.rc})")
        else:
            self._last_mqtt_ok = time.monotonic()

    def publish_update_button_availability(self, client: mqtt.Client | None, available: bool) -> None:
        topic = self.config.topics.update_availability
        payload = "online" if available else "offline"
        self._safe_publish(client, topic, payload, qos=1, retain=True)

    def start_update_checker(self, client: mqtt.Client) -> None:
        self._mqtt_client = client
        with self._update_checker_lock:
            if self._update_checker_thread and self._update_checker_thread.is_alive():
                return
            self._update_checker_stop_event.clear()
            thread = threading.Thread(target=self._update_checker_loop, name="pulse-version-check", daemon=True)
            self._update_checker_thread = thread
            thread.start()

    def stop_update_checker(self) -> None:
        with self._update_checker_lock:
            if not self._update_checker_thread:
                return
            self._update_checker_stop_event.set()
            self._update_checker_thread.join(timeout=self._update_interval_seconds)
            self._update_checker_thread = None

    def _update_checker_loop(self) -> None:
        interval = self._update_interval_seconds
        while not self._update_checker_stop_event.is_set():
            try:
                self.refresh_update_availability()
            except Exception as exc:
                self.log(f"update-check: unexpected error during cycle: {exc}")
            if self._update_checker_stop_event.wait(interval):
                break

    def refresh_update_availability(self) -> None:
        local_version = self._detect_local_version()
        remote_version = self._fetch_remote_version()
        if remote_version is None:
            self._set_update_availability(False)
            self._publish_latest_version(None)
            return
        update_available = self._remote_version_is_newer(remote_version, local_version)
        self.local_version = local_version
        self.latest_remote_version = remote_version
        self._set_update_availability(update_available, force=True)
        self._publish_latest_version(remote_version)
        state = "available" if update_available else "not available"
        self.log(
            f"update-check: remote={remote_version}, local={local_version or 'unknown'} -> update {state}",
        )

    def is_update_available(self) -> bool:
        with self._update_state_lock:
            return self.update_available

    def fetch_page_targets(self) -> list[dict[str, Any]]:
        with urllib.request.urlopen(self.config.devtools.discovery_url, timeout=self.config.devtools.timeout) as resp:  # nosec B310 - timeout in kwargs
            payload = json.load(resp)
        return [item for item in payload if item.get("type") == "page"]

    @staticmethod
    def pick_primary_target(pages: list[dict[str, Any]]) -> dict[str, Any] | None:
        for page in pages:
            url = page.get("url") or ""
            if url not in ("", "about:blank", "chrome://newtab/"):
                return page
        return pages[0] if pages else None

    def navigate(self, url: str) -> bool:
        if not url:
            self.log("navigate: empty url, ignoring request")
            return False

        # Remembered so an HA-recovery reload restores what the kiosk was actually
        # showing (a camera view, an automation-driven URL) instead of forcing it home.
        self._last_navigated_url = url

        try:
            pages = self.fetch_page_targets()
        except urllib.error.URLError as exc:
            self.log(
                f"navigate: cannot reach DevTools endpoint {self.config.devtools.discovery_url}: {exc}",
            )
            return False
        except json.JSONDecodeError as exc:
            self.log(f"navigate: invalid JSON from DevTools endpoint: {exc}")
            return False

        target = self.pick_primary_target(pages)
        if not target:
            self.log("navigate: no Chromium page targets available")
            return False

        ws_url = target.get("webSocketDebuggerUrl")
        if not ws_url:
            self.log("navigate: selected target is missing webSocketDebuggerUrl")
            return False

        try:
            ws = websocket.create_connection(ws_url, timeout=self.config.devtools.timeout)
        except Exception as exc:
            self.log(f"navigate: failed to open DevTools websocket: {exc}")
            return False

        try:
            msg = {
                "id": 1,
                "method": "Page.navigate",
                "params": {"url": url},
            }
            ws.send(json.dumps(msg))
            self.log(f"navigate: directed tab {target.get('id')} -> {url}")
            return True
        except Exception as exc:
            self.log(f"navigate: websocket send failed: {exc}")
            return False
        finally:
            ws.close()

    def handle_home(self) -> None:
        if not self.config.pulse_url:
            self.log("HOME command received but PULSE_URL is not set")
            return
        self.reload_url(self.config.pulse_url)

    def reload_url(self, url: str) -> bool:
        """Navigate to url with a cache-busting parameter, forcing a hard reload."""
        cache_buster = int(time.time() * 1000)  # milliseconds timestamp
        # Parse URL to add/update cache-busting parameter
        parsed = urllib.parse.urlparse(url)
        query_params = urllib.parse.parse_qs(parsed.query)
        query_params["_reload"] = [str(cache_buster)]
        new_query = urllib.parse.urlencode(query_params, doseq=True)
        new_url = urllib.parse.urlunparse(
            (
                parsed.scheme,
                parsed.netloc,
                parsed.path,
                parsed.params,
                new_query,
                parsed.fragment,
            )
        )
        return self.navigate(new_url)

    def handle_goto(self, payload: bytes) -> None:
        url = normalize_url(payload)
        if not url:
            self.log("GOTO command ignored: empty payload")
            return
        self.navigate(url)

    def handle_goto_with_overlay(self, payload: bytes) -> None:
        """Navigate to a URL with the overlay displayed on top."""
        url = normalize_url(payload)
        if not url:
            self.log("GOTO-WITH-OVERLAY command ignored: empty payload")
            return
        if not self.overlay_config.enabled:
            self.log("GOTO-WITH-OVERLAY falling back to direct navigation: overlay disabled")
            self.navigate(url)
            return
        # Build the overlay frame URL with the target URL as a query parameter
        overlay_host = self.overlay_config.bind_address
        if overlay_host in {"0.0.0.0", "::"}:  # nosec B104 - local service
            overlay_host = "localhost"
        if ":" in overlay_host and not overlay_host.startswith("["):
            overlay_host = f"[{overlay_host}]"
        encoded_url = urllib.parse.quote(url, safe="")
        frame_url = f"http://{overlay_host}:{self.overlay_config.port}/overlay/frame?url={encoded_url}"
        self.log(f"GOTO-WITH-OVERLAY: framing '{url}'")
        self.navigate(frame_url)

    def build_device_definition(self) -> dict[str, Any]:
        availability = {
            "topic": self.config.topics.availability,
            "pl_avail": "online",
            "pl_not_avail": "offline",
        }
        sanitized_hostname = sanitize_hostname_for_entity_id(self.config.hostname)
        home_button = build_button_entity(
            "Home",
            f"{self.config.hostname}_home",
            self.config.topics.home,
            sanitized_hostname,
        )
        reboot_button = build_button_entity(
            "Reboot",
            f"{self.config.hostname}_reboot",
            self.config.topics.reboot,
            sanitized_hostname,
            entity_category="config",
        )
        update_button = build_button_entity(
            "Update",
            f"{self.config.hostname}_update",
            self.config.topics.update,
            sanitized_hostname,
            entity_category="config",
            availability={
                "topic": self.config.topics.update_availability,
                "pl_avail": "online",
                "pl_not_avail": "offline",
            },
            json_attr_topic=f"{self.config.topics.telemetry}/version_meta",
        )

        volume_control = build_number_entity(
            "Audio Volume",
            f"{self.config.hostname}_control_volume",
            self.config.topics.volume,
            f"{self.config.topics.telemetry}/volume",
            sanitized_hostname,
            min_value=0,
            max_value=100,
            step=1,
            unit_of_measurement="%",
            icon="mdi:volume-high",
            entity_category="config",
        )

        theme_select = build_select_entity(
            "Overlay Theme",
            f"{self.config.hostname}_overlay_theme",
            self.config.topics.overlay_theme_command,
            self.config.topics.overlay_theme_state,
            sanitized_hostname,
            options=[theme_label(name) for name in theme_names()],
            icon="mdi:palette",
            entity_category="config",
        )

        self._refresh_font_options()
        font_select = build_select_entity(
            "Overlay Font",
            f"{self.config.hostname}_overlay_font",
            self.config.topics.overlay_font_command,
            self.config.topics.overlay_font_state,
            sanitized_hostname,
            options=self._font_options,
            icon="mdi:format-font",
            entity_category="config",
        )

        latest_version_sensor = {
            "platform": "sensor",
            "name": "Latest version",
            "default_entity_id": f"sensor.{sanitized_hostname}_latest_version",
            "unique_id": f"{self.config.hostname}_latest_version",
            "stat_t": f"{self.config.topics.telemetry}/latest_version",
            "entity_category": "diagnostic",
            "icon": "mdi:package-up",
        }

        telemetry_components = self._build_telemetry_components()

        components: dict[str, dict[str, Any]] = {
            "Home": home_button,
            "Reboot": reboot_button,
            "Update": update_button,
            "Audio Volume": volume_control,
            "Overlay Theme": theme_select,
            "Overlay Font": font_select,
            "Latest version": latest_version_sensor,
            **telemetry_components,
        }
        if self._brightness_supported:
            brightness_control = build_number_entity(
                "Screen Brightness",
                f"{self.config.hostname}_control_brightness",
                self.config.topics.brightness,
                f"{self.config.topics.telemetry}/brightness",
                sanitized_hostname,
                min_value=0,
                max_value=100,
                step=1,
                unit_of_measurement="%",
                icon="mdi:brightness-6",
                entity_category="config",
            )
            components["Screen Brightness"] = brightness_control

            day_brightness_control = build_number_entity(
                "Day Brightness",
                f"{self.config.hostname}_day_brightness",
                self.config.topics.day_brightness,
                f"{self.config.topics.telemetry}/day_brightness",
                sanitized_hostname,
                min_value=0,
                max_value=100,
                step=1,
                unit_of_measurement="%",
                icon="mdi:weather-sunny",
                entity_category="config",
            )
            components["Day Brightness"] = day_brightness_control

            night_brightness_control = build_number_entity(
                "Night Brightness",
                f"{self.config.hostname}_night_brightness",
                self.config.topics.night_brightness,
                f"{self.config.topics.telemetry}/night_brightness",
                sanitized_hostname,
                min_value=0,
                max_value=100,
                step=1,
                unit_of_measurement="%",
                icon="mdi:weather-night",
                entity_category="config",
            )
            components["Night Brightness"] = night_brightness_control

        return {
            "device": self.device_info,
            "origin": self.origin,
            "availability": availability,
            "cmps": components,
        }

    def _build_telemetry_components(self) -> dict[str, dict[str, Any]]:
        base_topic = self.config.topics.telemetry
        expire_after = max(self.config.telemetry_interval_seconds * 3, self.config.telemetry_interval_seconds + 5)
        sanitized_hostname = sanitize_hostname_for_entity_id(self.config.hostname)
        components: dict[str, dict[str, Any]] = {}
        for descriptor in TELEMETRY_SENSORS:
            if not descriptor.expose_sensor:
                continue
            cmps_entry: dict[str, Any] = {
                "platform": "sensor",
                "name": descriptor.name,
                "default_entity_id": f"sensor.{sanitized_hostname}_{descriptor.key}",
                "unique_id": f"{self.config.hostname}_telemetry_{descriptor.key}",
                "stat_t": f"{base_topic}/{descriptor.key}",
                "expire_after": expire_after,
            }
            if descriptor.entity_category:
                cmps_entry["entity_category"] = descriptor.entity_category
            if descriptor.unit:
                cmps_entry["unit_of_meas"] = descriptor.unit
            if descriptor.device_class:
                cmps_entry["dev_cla"] = descriptor.device_class
            if descriptor.state_class:
                cmps_entry["stat_cla"] = descriptor.state_class
            if descriptor.icon:
                cmps_entry["ic"] = descriptor.icon
            components[descriptor.name] = cmps_entry
        return components

    def publish_device_definition(self, client: mqtt.Client) -> None:
        payload = json.dumps(self.build_device_definition())
        self._safe_publish(client, self.config.topics.device, payload, qos=1, retain=True)

    def publish_availability(self, client: mqtt.Client, state: str) -> None:
        self._safe_publish(client, self.config.topics.availability, state, qos=1, retain=True)

    def on_connect(self, client, _userdata, _flags, reason_code, properties=None):
        if not _is_mqtt_success(reason_code):
            self.log(f"MQTT connection failed (reason={reason_code}, properties={properties})")
            return
        self.log(f"Connected to MQTT (reason={reason_code}); subscribing to topics")
        self._last_mqtt_ok = time.monotonic()
        self._mqtt_client = client
        client.subscribe(self.config.topics.home)
        client.subscribe(self.config.topics.goto)
        client.subscribe(self.config.topics.goto_with_overlay)
        client.subscribe(self.config.topics.update)
        client.subscribe(self.config.topics.reboot)
        client.subscribe(self.config.topics.volume)
        if self._brightness_supported:
            client.subscribe(self.config.topics.brightness)
            client.subscribe(self.config.topics.day_brightness)
            client.subscribe(self.config.topics.night_brightness)
        client.subscribe(self.config.topics.overlay_font_command)
        client.subscribe(self.config.topics.overlay_theme_command)
        if self.overlay_state:
            client.subscribe(self.assistant_topics.schedules_state)
            client.subscribe(self.assistant_topics.alarms_active)
            client.subscribe(self.assistant_topics.timers_active)
            client.subscribe(self.assistant_topics.reminders_active)
            client.subscribe(self.assistant_topics.info_card)
            earmuffs_state_topic = f"pulse/{self.config.hostname}/assistant/earmuffs/state"
            client.subscribe(earmuffs_state_topic)
            # Request current state by subscribing (retained message will be delivered)
            self.log("earmuffs: subscribed to state topic, waiting for retained message")
        # Subscribe to assistant heartbeat and availability for watchdog monitoring
        client.subscribe(self.assistant_topics.heartbeat)
        client.subscribe(self.assistant_topics.available)
        if self._outdoor_weather_client and self._outdoor_weather_client.mqtt_topic:
            client.subscribe(self._outdoor_weather_client.mqtt_topic)
        self.publish_device_definition(client)
        self.publish_availability(client, "online")
        self._publish_overlay_font_state(client)
        self._publish_overlay_theme_state(client)
        if self._brightness_supported:
            self._publish_brightness_targets_state(client)
        self._publish_version_metadata()
        # Publish cached latest version if available
        if self.latest_remote_version:
            self._publish_latest_version(self.latest_remote_version)
        try:
            self.refresh_update_availability()
        except Exception as exc:
            self.log(f"update-check: initial refresh failed: {exc}")
        self.publish_update_button_availability(client, self.is_update_available())
        self.start_update_checker(client)
        self.start_telemetry()
        self.start_ticker()
        self.start_weather_alerts()
        self.start_outdoor_weather()
        self.start_speaker_monitor()
        self.start_network_monitor()
        if self.overlay_state:
            # Start the HTTP server BEFORE announcing the boot refresh, otherwise the
            # photo-card re-fetches /overlay against a not-yet-listening port, fails, and
            # hides the overlay until its next poll (up to ~2 min). Server first, then emit.
            if self._overlay_http:
                self._overlay_http.start()
            self._emit_overlay_refresh(self.overlay_state.snapshot().version, "boot", client=client)
        self._start_watchdog()
        from pulse.systemd_notify import ready as sd_ready

        sd_ready()

    def on_disconnect(self, _client, _userdata, reason_code, properties=None):
        self.log(f"MQTT disconnected (reason={reason_code}, properties={properties})")

    def on_message(self, _client, _userdata, msg):
        if msg.topic == self.config.topics.home:
            self.handle_home()
        elif msg.topic == self.config.topics.goto:
            self.handle_goto(msg.payload)
        elif msg.topic == self.config.topics.goto_with_overlay:
            self.handle_goto_with_overlay(msg.payload)
        elif msg.topic == self.config.topics.update:
            self.handle_update()
        elif msg.topic == self.config.topics.reboot:
            self.handle_reboot()
        elif msg.topic == self.config.topics.volume:
            self.handle_volume(msg.payload)
        elif msg.topic == self.config.topics.brightness:
            self.handle_brightness(msg.payload)
        elif msg.topic == self.config.topics.day_brightness:
            self.handle_day_brightness(msg.payload)
        elif msg.topic == self.config.topics.night_brightness:
            self.handle_night_brightness(msg.payload)
        elif msg.topic == self.config.topics.overlay_font_command:
            self.handle_overlay_font(msg.payload)
        elif msg.topic == self.config.topics.overlay_theme_command:
            self.handle_overlay_theme(msg.payload)
        elif self.overlay_state and msg.topic == self.assistant_topics.info_card:
            self._handle_overlay_info_card(msg.payload)
        elif msg.topic == self.assistant_topics.heartbeat:
            self._last_assistant_heartbeat = time.monotonic()
        elif msg.topic == self.assistant_topics.available:
            value = msg.payload.decode("utf-8", errors="ignore").strip().lower() if msg.payload else ""
            self._assistant_available = value == "online"
            if self._assistant_available:
                self._last_assistant_heartbeat = time.monotonic()
        elif self.overlay_state and msg.topic in self._overlay_topic_handlers:
            handler = self._overlay_topic_handlers.get(msg.topic)
            if handler:
                handler(msg.payload)
        elif (
            self._outdoor_weather_client
            and self._outdoor_weather_client.mqtt_topic
            # topic_matches_sub, so a wildcard subscription (sensors/+/temp) works too.
            and mqtt.topic_matches_sub(self._outdoor_weather_client.mqtt_topic, msg.topic)
        ):
            self._outdoor_weather_client.push_mqtt(msg.payload)
        else:
            self.log(f"Received message on unexpected topic {msg.topic}")

    def _ensure_update_availability(self) -> bool:
        """Return whether an update is available, re-checking once if the cache says no.

        The periodic poll runs PULSE_VERSION_CHECKS_PER_DAY times a day (12 by
        default, and the allowed values bottom out at hourly), so a release cut
        minutes ago stays invisible for up to two hours. Gating an explicit,
        human-initiated update request on that cache makes the button look broken
        and forces a service restart to clear it. Polling faster is the wrong fix:
        the check is an unauthenticated GitHub API call and every kiosk on the
        network shares one 60-requests-per-hour budget. Instead, spend exactly one
        extra request at the moment someone actually asks.
        """
        if self.is_update_available():
            return True
        self.log("update: nothing cached; re-checking for a new release before giving up")
        try:
            self.refresh_update_availability()
        except Exception as exc:  # noqa: BLE001 - a failed check must not kill the request
            self.log(f"update: on-demand version check failed: {exc}")
        return self.is_update_available()

    def handle_update(self) -> None:
        if not self._ensure_update_availability():
            self.log("update: request ignored because no update is available")
            return
        if not self.update_lock.acquire(blocking=False):
            self.log("update: request ignored because another update is running")
            return
        self._overlay_update_active = True
        self._set_update_availability(False, force=True)
        thread = threading.Thread(target=self._perform_update, name="pulse-update", daemon=True)
        thread.start()

    def handle_reboot(self) -> None:
        if not self.reboot_lock.acquire(blocking=False):
            self.log("reboot: request ignored because another reboot is running")
            return
        thread = threading.Thread(target=self._perform_reboot, name="pulse-reboot", daemon=True)
        thread.start()

    def handle_volume(self, payload: bytes) -> None:
        """Handle volume control command from MQTT."""
        try:
            volume_str = payload.decode("utf-8", errors="ignore").strip()
            volume = int(float(volume_str))
        except (ValueError, TypeError):
            self.log(f"volume: invalid payload '{payload!r}', expected 0-100")
            return

        if audio.set_volume(volume, play_feedback=self.config.volume_feedback_enabled):
            sink = audio.find_audio_sink()
            self.log(f"volume: set to {volume}% on {sink or 'default sink'}")
            # Publish current volume state
            self._safe_publish(
                None,
                f"{self.config.topics.telemetry}/volume",
                str(volume),
                qos=0,
                retain=True,
            )
        else:
            self.log("volume: failed to set volume - no audio sink found")

    def handle_brightness(self, payload: bytes) -> None:
        """Handle brightness control command from MQTT."""
        if not self._brightness_supported:
            self.log("brightness: unsupported (no backlight device available)")
            return
        try:
            brightness_str = payload.decode("utf-8", errors="ignore").strip()
            brightness = int(float(brightness_str))
        except (ValueError, TypeError):
            self.log(f"brightness: invalid payload '{payload!r}', expected 0-100")
            return

        if display.set_brightness(brightness):
            device_path = display.find_backlight_device()
            self.log(f"brightness: set to {brightness}% on {device_path or 'default device'}")
            # Publish current brightness state
            self._safe_publish(
                None,
                f"{self.config.topics.telemetry}/brightness",
                str(brightness),
                qos=0,
                retain=True,
            )
        else:
            self.log("brightness: failed to set brightness - no backlight device found")

    def handle_day_brightness(self, payload: bytes) -> None:
        """Handle day brightness target from MQTT."""
        value = _decode_brightness_payload(payload, "day_brightness", logger=self.log)
        if value is None or value == self._day_brightness:
            return

        self._day_brightness = value
        self.log(f"day_brightness: set daytime target to {value}%")
        self._publish_brightness_targets_state(None)
        _persist_backlight_value(self._backlight_persisters, "DAY_BRIGHTNESS", value, logger=self.log)

    def handle_night_brightness(self, payload: bytes) -> None:
        """Handle night brightness target from MQTT."""
        value = _decode_brightness_payload(payload, "night_brightness", logger=self.log)
        if value is None or value == self._night_brightness:
            return

        self._night_brightness = value
        self.log(f"night_brightness: set nighttime target to {value}%")
        self._publish_brightness_targets_state(None)
        _persist_backlight_value(self._backlight_persisters, "NIGHT_BRIGHTNESS", value, logger=self.log)

    def _publish_brightness_targets_state(self, client: mqtt.Client | None) -> None:
        """Publish current day/night brightness targets to MQTT."""
        self._safe_publish(
            client,
            f"{self.config.topics.telemetry}/day_brightness",
            str(self._day_brightness),
            qos=0,
            retain=True,
        )
        self._safe_publish(
            client,
            f"{self.config.topics.telemetry}/night_brightness",
            str(self._night_brightness),
            qos=0,
            retain=True,
        )

    def handle_overlay_font(self, payload: bytes) -> None:
        """Handle overlay font selection from Home Assistant."""
        choice = payload.decode("utf-8", errors="ignore").strip()
        if not choice:
            self.log('overlay-font: ignoring empty payload ""')
            return
        normalized_choice: str | None
        if choice == OVERLAY_FONT_DEFAULT_OPTION:
            normalized_choice = None
        else:
            if choice not in self._font_option_set:
                self.log(f"overlay-font: '{choice}' is not an available font")
                return
            normalized_choice = choice
        if normalized_choice == self._overlay_font_override:
            return
        self._overlay_font_override = normalized_choice
        label = choice if normalized_choice else OVERLAY_FONT_DEFAULT_OPTION
        self.log(f"overlay-font: set to '{label}'")
        self._publish_overlay_font_state(None)
        self._apply_overlay_font_choice(reason="font")
        # Persisted to PULSE_OVERLAY_FONT, not PULSE_OVERLAY_FONT_FAMILY. Writing the pick
        # over the configured default used to destroy it: "System default" drifted to mean
        # whatever was picked last, and a default naming a font that isn't installed (the
        # shipped "Inter") vanished from the list the moment anything else was chosen.
        # Empty clears the override and restores the configured default.
        persist_preference("overlay_font", normalized_choice or "")

    def handle_overlay_theme(self, payload: bytes) -> None:
        """Handle a theme pick from Home Assistant or from the display."""
        choice = payload.decode("utf-8", errors="ignore").strip()
        if not choice:
            self.log('overlay-theme: ignoring empty payload ""')
            return
        # Both sides send the display label ("Solarized"); the wire and pulse.conf carry
        # the lowercase name. normalize_theme handles either, but an unknown value is
        # rejected here rather than silently resolving to the default -- a picker that
        # answers every mistake with "original" is impossible to debug from the wall.
        if not is_known_theme(choice):
            self.log(f"overlay-theme: '{choice}' is not a known theme")
            return
        normalized = normalize_theme(choice)
        if normalized == self._overlay_theme_name:
            return
        self._overlay_theme_name = normalized
        self.log(f"overlay-theme: set to '{normalized}'")
        self._publish_overlay_theme_state(None)
        self._apply_overlay_theme_choice(reason="theme")
        persist_preference("overlay_theme", normalized)

    def handle_overlay_clock_font(self, payload: bytes) -> None:
        """Handle clock font selection. Empty/"Same as overlay" makes the clock inherit."""
        choice = payload.decode("utf-8", errors="ignore").strip()
        normalized_choice: str | None
        if not choice or choice == OVERLAY_CLOCK_FONT_DEFAULT_OPTION:
            normalized_choice = None
        elif choice not in self._font_option_set:
            self.log(f"overlay-clock-font: '{choice}' is not an available font")
            return
        else:
            normalized_choice = choice
        if normalized_choice == self._overlay_clock_font_override:
            return
        self._overlay_clock_font_override = normalized_choice
        self.log(f"overlay-clock-font: set to '{choice or OVERLAY_CLOCK_FONT_DEFAULT_OPTION}'")
        # The clock stack lives outside _current_font_stack, so nudge the theme directly
        # rather than going through the overlay-font path, which short-circuits when the
        # overlay stack itself hasn't changed.
        if self.overlay_config.enabled:
            self._overlay_theme = self._build_overlay_theme(self._current_font_stack)
            if self._overlay_http:
                self._overlay_http.theme = self._overlay_theme
            if self.overlay_state:
                self._emit_overlay_refresh(self.overlay_state.snapshot().version, "clock_font")
        persist_preference("overlay_clock_font", normalized_choice or "")

    def _run_step(self, description: str, command: list[str], cwd: str | None) -> bool:
        display_cmd = " ".join(command)
        self.log(f"update: running {description}: {display_cmd}")
        try:
            subprocess.run(command, cwd=cwd, check=True)  # nosec B603 - hardcoded command array
            return True
        except FileNotFoundError as exc:
            self.log(f"update: command for {description} not found: {exc}")
        except subprocess.CalledProcessError as exc:
            self.log(f"update: {description} failed with exit code {exc.returncode}")
        return False

    def _show_update_progress(self, message: str) -> None:
        """Show update progress popup on overlay."""
        self._overlay_update_active = True
        if not self.overlay_state:
            return
        card_payload = {
            "type": "update",
            "title": "Updating Pulse",
            "text": message,
            "ts": time.time(),
        }
        change = self.overlay_state.update_info_card(card_payload)
        self._handle_overlay_change(change)

    def _hide_update_progress(self) -> None:
        """Hide update progress popup from overlay."""
        if self.overlay_state:
            change = self.overlay_state.update_info_card(None)
            self._handle_overlay_change(change)
        self._overlay_update_active = False

    def _perform_update(self) -> None:
        repo_dir = self.repo_dir
        steps: list[tuple[str, list[str], str | None]] = [
            ("git reset", ["git", "checkout", "."], repo_dir),
            (
                "git clean",
                [
                    "git",
                    "clean",
                    "-fd",
                    "--exclude=pulse.conf",
                    "--exclude=pulse.conf.*",
                    "--exclude=pulse-devices.conf",
                    "--exclude=pulse-mcp.conf",
                    # Machine-local files must be excluded here even when
                    # .gitignore covers them: this clean runs BEFORE git pull,
                    # so it consults the OLD checkout's .gitignore — an update
                    # crossing the commit that gitignored a file would delete
                    # it (this wiped every device's Wi-Fi band policy once,
                    # knocking the fleet back to unpinned 2.4 GHz).
                    "--exclude=config/wifi-band-policy",
                ],
                repo_dir,
            ),
            ("git pull", ["git", "pull", "--ff-only"], repo_dir),
            ("setup.sh", ["./setup.sh"], repo_dir),
        ]

        try:
            self.log("update: starting update cycle")
            self._show_update_progress("Updating PulseOS...")
            for description, command, cwd in steps:
                if not self._run_step(description, command, cwd):
                    self.log(f"update: aborted during {description}")
                    self._show_update_progress(f"Update failed during {description}")
                    # Keep the error message visible for a few seconds
                    time.sleep(3)
                    return
            self.log("update: finished successfully; services restarted by setup.sh")
            self._show_update_progress("Update complete! Restarting services...")
            # Keep success message visible briefly before hiding
            time.sleep(2)
        finally:
            self._hide_update_progress()
            self.update_lock.release()
            try:
                self.refresh_update_availability()
            except Exception as exc:
                self.log(f"update-check: failed to refresh availability after update: {exc}")

    @staticmethod
    def _is_update_info_card(data: dict[str, Any]) -> bool:
        card_type = str(data.get("type") or "").lower()
        category = str(data.get("category") or "").lower()
        return card_type == "update" or category == "update"

    def _perform_reboot(self) -> None:
        try:
            self.log("reboot: requesting safe reboot")
            subprocess.run(self._safe_reboot_command("mqtt: manual reboot"), check=True)  # nosec B603 - hardcoded command array
        except FileNotFoundError as exc:
            self.log(f"reboot: command not found: {exc}")
        except subprocess.CalledProcessError as exc:
            self.log(f"reboot: command failed with exit code {exc.returncode}")
        finally:
            self.reboot_lock.release()

    @staticmethod
    def _safe_reboot_command(reason: str) -> list[str]:
        script = "/opt/pulse-os/bin/safe-reboot.sh"
        if Path(script).exists():
            return ["sudo", script, reason]
        return ["sudo", "reboot", "now"]


def main():
    config = load_config()
    listener = KioskMqttListener(config)
    atexit.register(listener.stop_update_checker)
    atexit.register(listener.stop_telemetry)
    atexit.register(listener.stop_ticker)
    atexit.register(listener.stop_weather_alerts)
    atexit.register(listener.stop_outdoor_weather)
    atexit.register(listener.stop_speaker_monitor)
    atexit.register(listener.stop_network_monitor)
    atexit.register(listener.stop_overlay_server)
    atexit.register(listener._stop_watchdog)

    callback_kwargs: dict[str, object] = {}
    if hasattr(mqtt, "CallbackAPIVersion"):
        callback_kwargs["callback_api_version"] = mqtt.CallbackAPIVersion.VERSION2
    client = mqtt.Client(**callback_kwargs)
    client.on_connect = listener.on_connect
    client.on_disconnect = listener.on_disconnect
    client.on_message = listener.on_message
    client.will_set(
        config.topics.availability,
        payload="offline",
        qos=1,
        retain=True,
    )

    if config.mqtt_username:
        client.username_pw_set(config.mqtt_username, config.mqtt_password or "")
    if config.mqtt_tls_enabled:
        tls_kwargs: dict[str, object] = {}
        if config.mqtt_ca_cert:
            tls_kwargs["ca_certs"] = config.mqtt_ca_cert
        if config.mqtt_cert:
            tls_kwargs["certfile"] = config.mqtt_cert
        if config.mqtt_key:
            tls_kwargs["keyfile"] = config.mqtt_key
        tls_kwargs["tls_version"] = getattr(ssl, "PROTOCOL_TLS_CLIENT", ssl.PROTOCOL_TLS)
        client.tls_set(**tls_kwargs)

    listener.log(f"Connecting to MQTT broker {config.mqtt_host}:{config.mqtt_port}")
    client.connect(config.mqtt_host, config.mqtt_port, keepalive=60)
    client.loop_forever()


if __name__ == "__main__":
    main()
