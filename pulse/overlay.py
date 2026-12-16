"""
Overlay state management and HTML rendering

Manages the state of the browser overlay and renders it to HTML.

Architecture:
- OverlayStateManager: Thread-safe state container with change detection
- OverlaySnapshot: Immutable view of current state for rendering
- render_overlay_html(): Converts snapshot to complete HTML document

Overlay content includes:
- Clock display with timezone support
- Active timers with countdown and cancel buttons
- Ringing alarms/timers with stop/snooze controls
- Active reminders with completion/delay actions
- Now playing indicator for media
- Notification bar with badges for upcoming events
- Info cards: Alarms, reminders, calendar, weather, device controls, sounds

State is updated via methods like update_schedule_snapshot(), update_active_event(),
and update_info_card(). Each update returns an OverlayChange indicating if rendering
is needed. The HTML includes embedded CSS and JavaScript for client-side interactivity.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import re
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from html import escape as html_escape
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as get_package_version
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pulse import __version__
from pulse.assistant.schedule_service import parse_day_tokens
from pulse.overlay_assets import OVERLAY_CSS, OVERLAY_JS
from pulse.overlay_style import STYLE_TOKEN_DEFAULTS
from pulse.overlay_themes import DEFAULT_THEME, resolve_theme
from pulse.weather_alerts import BANNER_ALWAYS, TIER_RANK, banner_active

DEFAULT_FONT_STACK = '"Inter", "Segoe UI", "Helvetica Neue", sans-serif, "Noto Color Emoji"'
DEFAULT_CALENDAR_LOOKAHEAD_HOURS = 72
# The sentinel the font pickers carry for "no explicit pick". It named the system
# default before themes existed; now the face behind it is the active theme's, and a
# theme whose typeface is half its character (terminal, synthwave) is silently defeated
# by a leftover pick -- so the option says which one it means.
#
# Defined here and imported by the listener rather than declared in both: the two copies
# have to be byte-identical, because one side renders the option and the other compares
# against it, and a drift shows up as a font picker that silently does nothing.
OVERLAY_FONT_DEFAULT_OPTION = "Theme default"
WEATHER_ICON_DIR = Path(__file__).resolve().parent.parent / "assets" / "weather" / "icons"
# Default seconds a tap holds the normal overlay open during the sleep window.
DEFAULT_SLEEP_WAKE_SECONDS = 60


@dataclass(frozen=True)
class ClockConfig:
    """Definition for a single clock overlay slot."""

    key: str
    label: str
    timezone: str | None


@dataclass(frozen=True)
class OverlaySnapshot:
    """Immutable view of the overlay state for rendering."""

    version: int
    clocks: tuple[ClockConfig, ...]
    now_playing: str
    now_playing_state: str
    now_playing_image: str
    timers: tuple[dict[str, Any], ...]
    alarms: tuple[dict[str, Any], ...]
    reminders: tuple[dict[str, Any], ...]
    calendar_events: tuple[dict[str, Any], ...]
    active_alarm: dict[str, Any] | None
    active_timer: dict[str, Any] | None
    active_reminder: dict[str, Any] | None
    notifications: tuple[dict[str, Any], ...]
    timer_positions: dict[str, str]
    info_card: dict[str, Any] | None
    last_reason: str
    generated_at: float
    schedule_snapshot: dict[str, Any] | None
    earmuffs_enabled: bool
    update_available: bool
    ticker: tuple[dict[str, Any], ...] = ()
    # {"name": str, "kind": "bluetooth"|"wired"} while the configured speaker is
    # unreachable; None whenever it is reachable, unconfigured, or unknown.
    speaker_offline: dict[str, Any] | None = None
    # Active NWS alerts for this kiosk's location, most urgent first. See
    # pulse/weather_alerts.py for the shape of each entry.
    weather_alerts: tuple[dict[str, Any], ...] = ()
    # Latest WiFi/Ethernet reading as produced by pulse.network.status_payload, or
    # None before the first poll (or when the network pill is disabled), in which
    # case the pill renders nothing at all rather than guessing at a state.
    network: dict[str, Any] | None = None
    # Epoch seconds until which a tap holds the normal overlay open during the sleep
    # window. Server state rather than browser state on purpose: the photo card
    # replaces the overlay iframe's whole srcdoc on every refresh, which builds a NEW
    # window and would otherwise throw away an in-progress wake.
    sleep_wake_until: float = 0.0
    # Current outdoor reading from pulse/outdoor_weather.py ({"temp", "unit", "icon",
    # "condition"}), shown in the clock card's title row; None hides it.
    outdoor_weather: dict[str, Any] | None = None


@dataclass(frozen=True)
class OverlayChange:
    """Result metadata from a state mutation."""

    changed: bool
    version: int
    reason: str


def parse_clock_config(
    spec: str | None,
    *,
    default_label: str,
    log: Callable[[str], None] | None = None,
) -> tuple[ClockConfig, ...]:
    """Parse the overlay clock specification from an environment string.

    Only a single clock is supported. Format: `local` (or `system`) for the kiosk's
    local timezone, or `timezone=Custom Label` for a specific timezone with a label.
    If multiple entries are provided, only the first one is used.
    """

    def _log(message: str) -> None:
        if log:
            log(f"overlay: {message}")

    entries: list[tuple[str | None, str]] = []
    seen_local = False
    tokens: Iterable[str] = []
    if spec:
        tokens = (token.strip() for token in spec.split(","))
    for token in tokens:
        if not token:
            continue
        if "=" in token:
            zone, label = token.split("=", 1)
        else:
            zone, label = token, ""
        zone = zone.strip()
        label = label.strip()
        if not zone:
            continue
        if zone.lower() in {"local", "system"}:
            tz_name = None
            seen_local = True
            label = label or default_label
        else:
            tz_name = zone
            label = label or zone
            if not _is_timezone_valid(tz_name):
                _log(f"skipping invalid timezone '{zone}' in PULSE_OVERLAY_CLOCK")
                continue
        entries.append((tz_name, label))
        # Only use the first entry (single clock support)
        break
    if not seen_local:
        entries.insert(0, (None, default_label))
    # Ensure we have exactly one clock
    final_entry = entries[0] if entries else (None, default_label)
    config = ClockConfig(key="clock0", label=final_entry[1], timezone=final_entry[0])
    return (config,)


class OverlayStateManager:
    """Thread-safe container for overlay state and change detection."""

    def __init__(self, clocks: Sequence[ClockConfig] | None = None) -> None:
        self._lock = threading.Lock()
        self._clocks = tuple(clocks) if clocks else (ClockConfig("clock0", "Local", None),)
        self._timers: tuple[dict[str, Any], ...] = ()
        self._alarms: tuple[dict[str, Any], ...] = ()
        self._reminders: tuple[dict[str, Any], ...] = ()
        self._calendar_events: tuple[dict[str, Any], ...] = ()
        self._active_alarm: dict[str, Any] | None = None
        self._active_timer: dict[str, Any] | None = None
        self._active_reminder: dict[str, Any] | None = None
        self._notifications: tuple[dict[str, Any], ...] = ()
        self._schedule_snapshot: dict[str, Any] | None = None
        self._now_playing = ""
        self._now_playing_state = ""
        self._now_playing_image = ""
        self._info_card: dict[str, Any] | None = None
        self._timer_position_history: dict[str, str] = {}
        self._earmuffs_enabled = False
        self._update_available = False
        self._ticker: tuple[dict[str, Any], ...] = ()
        self._speaker_offline: dict[str, Any] | None = None
        self._weather_alerts: tuple[dict[str, Any], ...] = ()
        self._network: dict[str, Any] | None = None
        self._outdoor_weather: dict[str, Any] | None = None
        self._sleep_wake_until = 0.0
        self._version = 0
        self._last_reason = "init"
        self._last_updated = time.time()
        self._signatures = {
            "timers": "",
            "alarms": "",
            "reminders": "",
            "calendar_events": "",
            "active_alarm": "",
            "active_timer": "",
            "active_reminder": "",
            "notifications": "",
            "schedule_snapshot": "",
            "now_playing": "",
            "info_card": "",
            "earmuffs_enabled": "",
            "update_available": "",
            "ticker": "",
            "speaker_offline": "",
            "weather_alerts": "",
            "network": "",
            "outdoor_weather": "",
        }

    @property
    def clocks(self) -> tuple[ClockConfig, ...]:
        return self._clocks

    def configure_clock(self, clocks: Sequence[ClockConfig]) -> OverlayChange:
        new_clocks = tuple(clocks) if clocks else self._clocks
        with self._lock:
            if new_clocks == self._clocks:
                return OverlayChange(False, self._version, "clock")
            self._clocks = new_clocks
            return self._bump("clock")

    def update_now_playing(self, text: str, state: str = "", image: str = "") -> OverlayChange:
        normalized = text.strip()
        normalized_state = state.strip().lower()
        normalized_image = image.strip()
        with self._lock:
            image_sig = hashlib.sha256(normalized_image.encode()).hexdigest()[:8] if normalized_image else "0"
            sig = f"{normalized}|{normalized_state}|{image_sig}"
            if sig == self._signatures["now_playing"]:
                return OverlayChange(False, self._version, "now_playing")
            self._now_playing = normalized
            self._now_playing_state = normalized_state
            self._now_playing_image = normalized_image
            self._signatures["now_playing"] = sig
            return self._bump("now_playing")

    def update_schedule_snapshot(self, snapshot: dict[str, Any]) -> OverlayChange:
        timers = _coerce_dict_list(snapshot.get("timers"))
        alarms = _coerce_dict_list(snapshot.get("alarms"))
        reminders = _coerce_dict_list(snapshot.get("reminders"))
        calendar_events = _coerce_dict_list(snapshot.get("calendar_events"))
        snapshot_signature = _signature(snapshot)
        timer_signature = _signature(timers)
        alarm_signature = _signature(alarms)
        reminder_signature = _signature(reminders)
        calendar_signature = _signature(calendar_events)
        changed = False
        with self._lock:
            if timer_signature != self._signatures["timers"]:
                self._timers = tuple(copy.deepcopy(item) for item in timers)
                self._signatures["timers"] = timer_signature
                reserved_slots = 0
                if self._active_timer:
                    reserved_slots += 1
                if self._active_alarm:
                    reserved_slots += 1
                new_positions = _compute_timer_positions(self._timers, reserved_slots=reserved_slots)
                self._refresh_timer_positions(new_positions)
                changed = True
            if alarm_signature != self._signatures["alarms"]:
                self._alarms = tuple(copy.deepcopy(item) for item in alarms)
                self._signatures["alarms"] = alarm_signature
                changed = True
            if reminder_signature != self._signatures["reminders"]:
                self._reminders = tuple(copy.deepcopy(item) for item in reminders)
                self._signatures["reminders"] = reminder_signature
                changed = True
            if calendar_signature != self._signatures["calendar_events"]:
                self._calendar_events = tuple(copy.deepcopy(item) for item in calendar_events)
                self._signatures["calendar_events"] = calendar_signature
                changed = True
            if snapshot_signature != self._signatures["schedule_snapshot"]:
                self._schedule_snapshot = copy.deepcopy(snapshot)
                self._signatures["schedule_snapshot"] = snapshot_signature
                changed = True
            if not changed:
                return OverlayChange(False, self._version, "schedules")
            return self._bump("schedules")

    def update_active_event(self, event_type: str, payload: dict[str, Any] | None) -> OverlayChange:
        normalized = _normalize_active_payload(payload)
        signature = _signature(normalized)
        if event_type == "alarm":
            field = "active_alarm"
        elif event_type == "timer":
            field = "active_timer"
        else:
            field = "active_reminder"
        previous_timer = self._active_timer if event_type == "timer" else None
        with self._lock:
            if signature == self._signatures[field]:
                return OverlayChange(False, self._version, field)
            if event_type == "alarm":
                self._active_alarm = normalized
            elif event_type == "timer":
                self._active_timer = normalized
                if normalized is None and previous_timer:
                    prev_id = _extract_event_id(previous_timer)
                    if prev_id:
                        self._timer_position_history.pop(prev_id, None)
            else:
                self._active_reminder = normalized
            self._signatures[field] = signature
            return self._bump(field)

    def update_notifications(self, notifications: Sequence[dict[str, Any]]) -> OverlayChange:
        normalized = tuple(copy.deepcopy(item) for item in notifications if isinstance(item, dict))
        signature = _signature(normalized)
        with self._lock:
            if signature == self._signatures["notifications"]:
                return OverlayChange(False, self._version, "notifications")
            self._notifications = normalized
            self._signatures["notifications"] = signature
            return self._bump("notifications")

    def _refresh_timer_positions(self, new_positions: dict[str, str]) -> None:
        active_timer_id = _extract_event_id(self._active_timer)
        refreshed: dict[str, str] = {}
        if active_timer_id and active_timer_id in self._timer_position_history:
            refreshed[active_timer_id] = self._timer_position_history[active_timer_id]
        refreshed.update(new_positions)
        self._timer_position_history = refreshed

    def update_info_card(self, card: dict[str, Any] | None) -> OverlayChange:
        normalized: dict[str, Any] | None = None
        if isinstance(card, dict):
            text = str(card.get("text") or "").strip()
            category = str(card.get("category") or "").strip()
            title = str(card.get("title") or "").strip()
            raw_card_type = str(card.get("type") or "").strip()
            card_type = raw_card_type.lower()
            state = str(card.get("state") or "").strip()
            normalized = {}
            if text:
                normalized["text"] = text
            if category:
                normalized["category"] = category
            if title:
                normalized["title"] = title
            if card_type:
                normalized["type"] = card_type
            if state:
                normalized["state"] = state.lower()
            ts_value = card.get("ts")
            if ts_value is not None:
                try:
                    normalized["ts"] = float(ts_value)
                except (TypeError, ValueError):
                    pass
            alarms_payload = card.get("alarms")
            if isinstance(alarms_payload, list):
                alarms_list = [copy.deepcopy(item) for item in alarms_payload if isinstance(item, dict)]
                if alarms_list:
                    normalized["alarms"] = alarms_list
            sounds_payload = card.get("sounds")
            if isinstance(sounds_payload, list):
                sounds_list = [copy.deepcopy(item) for item in sounds_payload if isinstance(item, dict)]
                if sounds_list:
                    normalized["sounds"] = sounds_list
            defaults_payload = card.get("defaults")
            if isinstance(defaults_payload, dict) and defaults_payload:
                normalized["defaults"] = copy.deepcopy(defaults_payload)
            events_payload = card.get("events")
            if isinstance(events_payload, list):
                events_list = [copy.deepcopy(item) for item in events_payload if isinstance(item, dict)]
                if events_list:
                    normalized["events"] = events_list
            if card_type == "weather_alerts":
                try:
                    normalized["index"] = max(0, int(card.get("index") or 0))
                except (TypeError, ValueError):
                    normalized["index"] = 0
            if card_type == "weather":
                days_payload = card.get("days")
                if isinstance(days_payload, list):
                    day_entries = [
                        {
                            "label": str(day.get("label") or ""),
                            "high": day.get("high"),
                            "low": day.get("low"),
                            "precip": day.get("precip"),
                            "icon": day.get("icon"),
                        }
                        for day in days_payload
                        if isinstance(day, dict)
                    ]
                    if day_entries:
                        normalized["days"] = day_entries
                subtitle_value = card.get("subtitle")
                if subtitle_value:
                    normalized["subtitle"] = str(subtitle_value)
                units_value = card.get("units")
                if units_value is not None:
                    normalized["units"] = str(units_value)
                current_payload = card.get("current")
                if isinstance(current_payload, dict):
                    normalized["current"] = {
                        "label": str(current_payload.get("label") or ""),
                        "temp": current_payload.get("temp"),
                        "units": current_payload.get("units"),
                        "description": current_payload.get("description"),
                        "icon": current_payload.get("icon"),
                    }
            elif card_type == "lights":
                subtitle_value = card.get("subtitle")
                if subtitle_value:
                    normalized["subtitle"] = str(subtitle_value)
                lights_payload = card.get("lights")
                if isinstance(lights_payload, list):
                    light_entries = [copy.deepcopy(item) for item in lights_payload if isinstance(item, dict)]
                    if light_entries:
                        normalized["lights"] = light_entries
            elif card_type == "routines":
                subtitle_value = card.get("subtitle")
                if subtitle_value:
                    normalized["subtitle"] = str(subtitle_value)
                routines_payload = card.get("routines")
                if isinstance(routines_payload, list):
                    routine_entries = [copy.deepcopy(item) for item in routines_payload if isinstance(item, dict)]
                    if routine_entries:
                        normalized["routines"] = routine_entries
            elif card_type == "health":
                subtitle_value = card.get("subtitle")
                if subtitle_value:
                    normalized["subtitle"] = str(subtitle_value)
                items_payload = card.get("items")
                if isinstance(items_payload, list):
                    item_entries = [copy.deepcopy(item) for item in items_payload if isinstance(item, dict)]
                    if item_entries:
                        normalized["items"] = item_entries
            elif card_type == "device_controls":
                brightness_supported = bool(card.get("brightness_supported"))
                normalized["brightness_supported"] = brightness_supported
                brightness_value = _coerce_percent(card.get("brightness"))
                if brightness_supported and brightness_value is not None:
                    normalized["brightness"] = brightness_value
                volume_supported_raw = card.get("volume_supported")
                volume_supported = True if volume_supported_raw is None else bool(volume_supported_raw)
                normalized["volume_supported"] = volume_supported
                volume_value = _coerce_percent(card.get("volume"))
                if volume_supported and volume_value is not None:
                    normalized["volume"] = volume_value
                for key in ("day_brightness", "night_brightness"):
                    target = _coerce_percent(card.get(key))
                    if brightness_supported and target is not None:
                        normalized[key] = target
                fonts_payload = card.get("fonts")
                if isinstance(fonts_payload, list):
                    fonts = [str(name) for name in fonts_payload if str(name).strip()]
                    if fonts:
                        normalized["fonts"] = fonts
                        normalized["font"] = str(card.get("font") or fonts[0])
                clock_fonts_payload = card.get("clock_fonts")
                if isinstance(clock_fonts_payload, list):
                    clock_fonts = [str(name) for name in clock_fonts_payload if str(name).strip()]
                    if clock_fonts:
                        normalized["clock_fonts"] = clock_fonts
                        normalized["clock_font"] = str(card.get("clock_font") or clock_fonts[0])
                normalized["home_supported"] = bool(card.get("home_supported"))
                normalized["reboot_supported"] = bool(card.get("reboot_supported"))
            if not normalized:
                normalized = None
        signature = _signature(normalized)
        with self._lock:
            if signature == self._signatures["info_card"]:
                return OverlayChange(False, self._version, "info_card")
            self._info_card = normalized
            self._signatures["info_card"] = signature
            return self._bump("info_card")

    def update_earmuffs_enabled(self, enabled: bool) -> OverlayChange:
        signature = str(enabled)
        with self._lock:
            if signature == self._signatures["earmuffs_enabled"]:
                return OverlayChange(False, self._version, "earmuffs_enabled")
            self._earmuffs_enabled = enabled
            self._signatures["earmuffs_enabled"] = signature
            return self._bump("earmuffs_enabled")

    def set_ticker(self, quotes: Sequence[dict[str, Any]]) -> OverlayChange:
        """Store the latest stock quotes for the ticker bar.

        Bumps the overlay version (which nudges the photo-card to refetch) only when the
        SET OF SYMBOLS changes — i.e. when the ticker first populates after boot, or the
        configured symbols change — NOT on every price tick. That makes the bar appear
        promptly at startup without reloading the overlay iframe on every poll; ordinary
        price updates ride the card's normal refresh cadence.
        """
        normalized = tuple(dict(item) for item in quotes if isinstance(item, dict))
        signature = ",".join(str(item.get("symbol", "")) for item in normalized)
        with self._lock:
            self._ticker = normalized
            if signature == self._signatures["ticker"]:
                return OverlayChange(False, self._version, "ticker")
            self._signatures["ticker"] = signature
            return self._bump("ticker")

    def wake_from_sleep(self, seconds: float) -> OverlayChange:
        """Hold the normal overlay open for `seconds` during the sleep window.

        Deliberately does NOT bump the version. A bump makes the photo card refetch and
        swap the iframe, and the swap is the very thing that used to cancel the wake --
        so bumping here would fight the fix. The deadline reaches the browser on the
        next refresh that happens for some other reason, and until then the tab that
        asked for it is already awake from its own local copy.
        """
        with self._lock:
            deadline = time.time() + max(0.0, seconds)
            # Never shorten an existing wake: two taps in a row should extend the hold,
            # and a stale in-flight request must not cut a fresh tap short.
            self._sleep_wake_until = max(self._sleep_wake_until, deadline)
            return OverlayChange(False, self._version, "sleep_wake")

    def update_update_available(self, available: bool) -> OverlayChange:
        signature = str(available)
        with self._lock:
            if signature == self._signatures["update_available"]:
                return OverlayChange(False, self._version, "update_available")
            self._update_available = available
            self._signatures["update_available"] = signature
            return self._bump("update_available")

    def update_speaker_offline(self, speaker: dict[str, Any] | None) -> OverlayChange:
        """Record that the configured speaker is (un)reachable.

        Pass None for reachable/unconfigured/unknown. Bumps only on a real transition,
        so the poll loop can call this every cycle without churning the overlay version.
        """
        normalized = dict(speaker) if speaker else None
        signature = "" if normalized is None else f"{normalized.get('kind', '')}:{normalized.get('name', '')}"
        with self._lock:
            if signature == self._signatures["speaker_offline"]:
                return OverlayChange(False, self._version, "speaker_offline")
            self._speaker_offline = normalized
            self._signatures["speaker_offline"] = signature
            return self._bump("speaker_offline")

    def update_network(self, network: dict[str, Any] | None) -> OverlayChange:
        """Record the latest WiFi/Ethernet reading.

        Signed on the *rendered* fields only — bar count, link states, SSID/AP — and
        deliberately not on the raw dBm. Signal strength jitters by a few dB every poll
        even on a stationary display, and signing it would bump the overlay version on
        every single cycle, reloading the photo card underneath roughly twice a minute
        forever. The pill draws bars, so bars are what a change means.
        """
        normalized = dict(network) if network else None
        if normalized is None:
            signature = ""
        else:
            signature = ":".join(
                str(normalized.get(key, "")) for key in ("wifi_present", "wifi_up", "bars", "ssid", "bssid", "ethernet")
            )
        with self._lock:
            # Stored unconditionally, even when the signature matches: the info card
            # reads dBm and IP straight off the snapshot, so an open card should track
            # the live numbers rather than freeze at whatever bumped the version last.
            self._network = normalized
            if signature == self._signatures["network"]:
                return OverlayChange(False, self._version, "network")
            self._signatures["network"] = signature
            return self._bump("network")

    def set_weather_alerts(self, alerts: Sequence[dict[str, Any]], *, banner_minutes: int = 0) -> OverlayChange:
        """Store the active NWS alerts for this location, most urgent first.

        Signed on the alert IDs plus each one's banner eligibility, NOT on the whole
        payload: NWS reissues the same alert every few minutes with a nudged `expires`,
        and signing the full body would bump the overlay version — reloading the photo
        card — on every one of those no-op updates. What actually changes the display is
        an alert arriving, leaving, or aging out of its banner window, so those are what
        this watches. banner_minutes must match the theme's window for the aging-out
        transition to be caught on the poll that crosses it.
        """
        normalized = tuple(copy.deepcopy(item) for item in alerts if isinstance(item, dict))
        signature = ",".join(
            f"{item.get('id', '')}:{'b' if banner_active(item, banner_minutes=banner_minutes) else '-'}"
            for item in normalized
        )
        with self._lock:
            self._weather_alerts = normalized
            if signature == self._signatures["weather_alerts"]:
                return OverlayChange(False, self._version, "weather_alerts")
            self._signatures["weather_alerts"] = signature
            return self._bump("weather_alerts")

    def set_outdoor_weather(self, reading: dict[str, Any] | None) -> OverlayChange:
        """Store the current outdoor reading shown beside the clock's room name.

        Signed on the rendered fields only, not on `fetched_at`: every poll carries a new
        timestamp, and signing it would reload the photo card each time even though the
        same "44°F · Clear" is on screen.
        """
        normalized = dict(reading) if reading else None
        signature = (
            ":".join(str(normalized.get(key, "")) for key in ("temp", "unit", "icon", "condition"))
            if normalized
            else ""
        )
        with self._lock:
            self._outdoor_weather = normalized
            if signature == self._signatures["outdoor_weather"]:
                return OverlayChange(False, self._version, "outdoor_weather")
            self._signatures["outdoor_weather"] = signature
            return self._bump("outdoor_weather")

    def snapshot(self) -> OverlaySnapshot:
        with self._lock:
            return OverlaySnapshot(
                version=self._version,
                clocks=self._clocks,
                now_playing=self._now_playing,
                now_playing_state=self._now_playing_state,
                now_playing_image=self._now_playing_image,
                timers=tuple(copy.deepcopy(item) for item in self._timers),
                alarms=tuple(copy.deepcopy(item) for item in self._alarms),
                reminders=tuple(copy.deepcopy(item) for item in self._reminders),
                calendar_events=tuple(copy.deepcopy(item) for item in self._calendar_events),
                active_alarm=copy.deepcopy(self._active_alarm),
                active_timer=copy.deepcopy(self._active_timer),
                active_reminder=copy.deepcopy(self._active_reminder),
                notifications=tuple(copy.deepcopy(item) for item in self._notifications),
                timer_positions=copy.deepcopy(self._timer_position_history),
                info_card=copy.deepcopy(self._info_card),
                last_reason=self._last_reason,
                generated_at=time.time(),
                schedule_snapshot=copy.deepcopy(self._schedule_snapshot),
                earmuffs_enabled=self._earmuffs_enabled,
                update_available=self._update_available,
                ticker=tuple(dict(item) for item in self._ticker),
                speaker_offline=copy.deepcopy(self._speaker_offline),
                weather_alerts=tuple(copy.deepcopy(item) for item in self._weather_alerts),
                network=copy.deepcopy(self._network),
                sleep_wake_until=self._sleep_wake_until,
                outdoor_weather=copy.deepcopy(self._outdoor_weather),
            )

    def _bump(self, reason: str) -> OverlayChange:
        self._version += 1
        self._last_reason = reason
        self._last_updated = time.time()
        return OverlayChange(True, self._version, reason)


def _signature(value: Any) -> str:
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        return repr(value)


def _coerce_dict_list(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    return []


def _coerce_percent(value: Any) -> int | None:
    """Clamp a numeric value to 0-100%, returning None when invalid."""
    try:
        percent = int(float(value))
    except (TypeError, ValueError):
        return None
    return max(0, min(100, percent))


def _normalize_active_payload(payload: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    state = str(payload.get("state") or "").lower()
    if state not in {"ringing", "active", "pre_alarm"}:
        return None
    normalized: dict[str, Any] = {"state": state}
    event = payload.get("event")
    if isinstance(event, dict):
        normalized["event"] = copy.deepcopy(event)
    if state == "pre_alarm":
        try:
            normalized["minutes_until_fire"] = int(payload.get("minutes_until_fire") or 0)
        except (TypeError, ValueError):
            normalized["minutes_until_fire"] = 0
    return normalized


def _is_timezone_valid(zone_name: str) -> bool:
    try:
        ZoneInfo(zone_name)
        return True
    except ZoneInfoNotFoundError:
        return False


@dataclass(frozen=True)
class OverlayTheme:
    """Styling and behaviour knobs for the rendered overlay.

    The styling half is now just a theme NAME plus the handful of per-device overrides
    that survived: everything else lives in pulse/overlay_themes.py as token overrides,
    and the stylesheet's own :root carries the defaults those diff against. What used
    to be four colour fields wired to four pulse.conf variables is one name, because a
    display is picked from a list on the wall rather than assembled a colour at a time.
    """

    # Which token set. Unknown names resolve to the default rather than raising -- see
    # resolve_theme() for why a kiosk must never fail closed on this value.
    name: str = DEFAULT_THEME
    # Per-device accent override, empty to use the theme's. Kept when the other colour
    # variables went because this fleet genuinely uses it: each room runs a different
    # accent, so it identifies the display rather than styling it.
    accent_color: str = ""
    show_notification_bar: bool = True
    # The resolved stack for the live font pick, empty to use the theme's font. The
    # pick wins over the theme on purpose: someone who chose a face on the wall did so
    # more recently and more deliberately than whoever set the theme.
    font_family: str = ""
    show_ticker: bool = False
    ticker_scroll_speed: int = 60  # pixels per second
    ticker_emoji: bool = True
    ticker_label_mode: str = "auto"  # "name" | "ticker" | "auto" (name for indices, symbol otherwise)
    # Minutes a brand-new weather alert gets a banner before collapsing to the pill.
    # 0 disables banners entirely; the pill still carries every active alert.
    # Empty means the clock inherits font_family. The clock is the one element rendered
    # at 100px+, where a face chosen to be legible in a 14px badge often looks wrong.
    clock_font_family: str = ""
    weather_alert_banner_minutes: int = BANNER_ALWAYS
    # Seconds each alert holds the banner when several are active; 0 shows only the most
    # urgent. Floor of 5s is enforced client-side.
    weather_alert_rotate_seconds: int = 30
    # Sleep mode: a wall-clock window during which the overlay goes opaque black and
    # shows nothing but a large dim clock. Both ends are "HH:MM"; empty (either one)
    # disables the feature. Stored as text rather than minutes because this is what a
    # human typed into pulse.conf and what gets echoed back in the config card.
    sleep_start: str = ""
    sleep_end: str = ""
    # Seconds a tap restores the normal overlay before it slides back to the clock.
    # 0 disables tap-to-wake entirely.
    sleep_wake_seconds: int = 60


CELL_ORDER = (
    "top-left",
    "top-center",
    "top-right",
    "middle-left",
    "center",
    "middle-right",
    "bottom-left",
    "bottom-center",
    "bottom-right",
)

CLOCK_POSITION = "bottom-left"

# The date under the clock is a token template. Templates travel to the browser whole
# and overlay.js only substitutes, so a new arrangement costs a config edit rather than
# a release -- the exact wording changed four times before this one settled.
CLOCK_DATE_TOKENS = (
    "weekday",  # Tuesday
    "month",  # September
    "day",  # 1
    "ordinal",  # 1st
    "year",  # 2026
)

# Names for the arrangements worth having on hand. Anything else can be spelled out
# as a template, e.g. PULSE_OVERLAY_CLOCK_DATE_FORMAT="{weekday}, {day} {month}".
CLOCK_DATE_PRESETS = {
    "long": "{weekday}, {month} {day}, {year}",  # Tuesday, September 1, 2026
    "long-no-year": "{weekday}, {month} {day}",  # Tuesday, September 1
    "ordinal": "{weekday}, {month} {ordinal}",  # Tuesday, September 1st
    "ordinal-year": "{weekday}, {month} {ordinal}, {year}",  # Tuesday, September 1st, 2026
    "day-first": "{weekday} {day} {month} {year}",  # Tuesday 1 September 2026
    "day-first-no-year": "{weekday} {day} {month}",  # Tuesday 1 September
}
DEFAULT_CLOCK_DATE_FORMAT = "long"

# Long enough for any sensible arrangement of five tokens, short enough that a
# runaway config value cannot push the clock card off the screen.
MAX_CLOCK_DATE_FORMAT_LENGTH = 120

_CLOCK_DATE_TOKEN_RE = re.compile(r"{([^{}]*)}")


def resolve_clock_date_format(value: str | None) -> str:
    """Return the token template for a preset name or a literal template.

    Anything unrecognised falls back to the default preset: a kiosk showing the wrong
    arrangement is a nuisance, but one showing a raw `{month}` or a blank line is a
    bug report.
    """

    candidate = (value or "").strip()
    default = CLOCK_DATE_PRESETS[DEFAULT_CLOCK_DATE_FORMAT]
    if not candidate:
        return default
    preset = CLOCK_DATE_PRESETS.get(candidate.lower())
    if preset:
        return preset
    if len(candidate) > MAX_CLOCK_DATE_FORMAT_LENGTH:
        return default
    tokens = _CLOCK_DATE_TOKEN_RE.findall(candidate)
    if tokens and all(token in CLOCK_DATE_TOKENS for token in tokens):
        return candidate
    return default


INFO_CARD_BLOCKED_CELLS = {
    "top-center",
    "top-right",
    "center",
    "middle-right",
    "bottom-center",
    "bottom-right",
}

TIMER_POSITION_MAP = {
    1: ("center",),
    2: ("middle-left", "middle-right"),
    3: ("middle-left", "middle-right", "top-center"),
    4: ("top-left", "top-right", "middle-left", "middle-right"),
}

ICON_MAP = {
    "help": "&#10067;",  # ❓
    "config": "&#9881;",  # ⚙️
    "alarm": "&#128276;",  # 🔔
    "alarm_ringing": "&#128276;",
    "timer": "&#9201;",
    "reminder": "&#128221;",
    "calendar": "&#128197;",
    "earmuffs": "&#127911;",  # 🎧
    "update": "&#128260;",  # 🔄
    "sound": "&#127925;",  # 🎵
    "market": "&#128200;",  # 📈
    "speaker_off": "&#128263;",  # 🔇
    "weather_alert": "&#9888;",  # ⚠
    "wifi_off": "&#128683;",  # 🚫 — overlaid on the bars when there is no WiFi link
    "ethernet": "&#128268;",  # 🔌
}


def _pick_available_cell(occupied: set[str], preferred: Sequence[str], fallback: str) -> str:
    for cell in preferred:
        if cell not in occupied:
            return cell
    return fallback


def _format_ticker_number(value: Any) -> str:
    try:
        return f"{float(value):,.2f}"
    except (TypeError, ValueError):
        return "—"


def _ticker_move_emoji(pct: float) -> str:
    """A little accent for outsized moves (empty for ordinary days)."""
    if pct >= 10:
        return "🚀"
    if pct >= 5:
        return "🔥"
    if pct <= -10:
        return "🧊"
    if pct <= -5:
        return "📉"
    return ""


def _ticker_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _ticker_display_label(quote: dict[str, Any], mode: str) -> str:
    """Raw (unescaped) display name for a quote under the configured label mode.

    "auto": friendly name for indices (symbols with a caret prefix, e.g. ^SPX), ticker
    symbol for everything else (avoids long/truncated ETF/stock names).
    """
    symbol = str(quote.get("symbol") or "")
    name = str(quote.get("label") or "")
    use_symbol = mode == "ticker" or (mode == "auto" and not symbol.startswith("^"))
    if use_symbol:
        return (symbol.lstrip("^") or name).strip()  # e.g. "^SPX" -> "SPX", "VTI" -> "VTI"
    return (name or symbol).strip()


def _build_ticker_bar(snapshot: OverlaySnapshot, theme: OverlayTheme) -> str:
    quotes = snapshot.ticker or ()
    mode = theme.ticker_label_mode  # "name" | "ticker" | "auto"
    items: list[str] = []
    for quote in quotes:
        if not isinstance(quote, dict):
            continue
        label = html_escape(_ticker_display_label(quote, mode))
        if not label:
            continue
        price = _ticker_float(quote.get("price"))
        change = _ticker_float(quote.get("change"))
        pct = _ticker_float(quote.get("change_pct"))
        if price is None or change is None or pct is None:
            continue
        raw_is_up = quote.get("is_up")
        is_up = bool(raw_is_up) if raw_is_up is not None else change >= 0
        direction = "up" if is_up else "down"
        arrow = "▲" if is_up else "▼"
        change_text = f"{arrow} {abs(change):,.2f} ({abs(pct):.2f}%)"
        emoji_markup = ""
        if theme.ticker_emoji:
            emoji = _ticker_move_emoji(pct)
            if emoji:
                emoji_markup = f'<span class="pulse-ticker__emoji">{emoji}</span>'
        after_hours_markup = ""
        after_hours = quote.get("after_hours")
        if after_hours is not None:
            after_hours_markup = f'<span class="pulse-ticker__ah">AH {_format_ticker_number(after_hours)}</span>'
        # Freshness marker. Invisible on a healthy bar: an explicit exchange delay wins
        # (it's a property of the feed), otherwise a clock appears only once the quote has
        # gone cold — see stock_ticker.annotate_staleness for when that's evaluated.
        freshness_markup = ""
        delayed_by = _ticker_float(quote.get("delayed_by"))
        if delayed_by is not None and delayed_by > 0:
            freshness_markup = f'<span class="pulse-ticker__delay">{int(delayed_by)}m</span>'
        elif quote.get("is_stale"):
            freshness_markup = '<span class="pulse-ticker__stale">⏱</span>'
        items.append(
            f'<span class="pulse-ticker__item pulse-ticker__item--{direction}">'
            f'<span class="pulse-ticker__label">{label}</span>'
            f'<span class="pulse-ticker__price">{_format_ticker_number(price)}</span>'
            f'<span class="pulse-ticker__change">{change_text}</span>'
            f"{after_hours_markup}{freshness_markup}{emoji_markup}"
            f"</span>"
        )
    if not items:
        return ""
    track_items = "".join(items)
    speed = max(10, int(theme.ticker_scroll_speed or 60))
    # The item set is duplicated so the marquee loops seamlessly. overlay.js measures the
    # real track width to set a constant px/sec duration and a wall-clock animation phase,
    # so the scroll survives the photo-card's periodic iframe reloads without jumping.
    return (
        '<div class="pulse-ticker" aria-hidden="true">'
        f'<div class="pulse-ticker__track" data-ticker-track data-speed="{speed}">'
        f"{track_items}{track_items}"
        "</div></div>"
    )


# How many symbols the notification-bar pill summarizes. Three covers the default
# ^SPX/^DJI/^NDX set without crowding the other badges — the scrolling bar below carries
# the full list, prices included.
_MARKET_PILL_MAX = 3


def _market_pill_quotes(quotes: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """The (at most three) quotes the pill summarizes.

    Indices win whenever any are configured — the pill is meant to read as "the market",
    so a caret symbol beats whatever equities happen to come first. With no indices at all
    (an all-equities symbol list), the first few configured symbols are the stand-in.
    """
    usable = [
        quote for quote in quotes if isinstance(quote, dict) and _ticker_float(quote.get("change_pct")) is not None
    ]
    indices = [quote for quote in usable if str(quote.get("symbol") or "").startswith("^")]
    return (indices or usable)[:_MARKET_PILL_MAX]


def _build_market_pill(snapshot: OverlaySnapshot, theme: OverlayTheme) -> str:
    """Compact market summary badge for the notification bar.

    Appears and disappears with the ticker bar itself: the caller gates on
    theme.show_ticker, and the ticker thread pushes an empty quote list whenever the
    configured hours mode says the bar shouldn't show, so an off-hours pill is impossible.

    Deliberately numbers-only (arrow + percent, no labels) because badge space is scarce;
    the index names are spelled out in the aria-label/tooltip, and in full on the bar.
    """
    picks = _market_pill_quotes(snapshot.ticker or ())
    if not picks:
        return ""
    moves: list[str] = []
    described: list[str] = []
    for quote in picks:
        pct = _ticker_float(quote.get("change_pct"))
        if pct is None:
            continue
        raw_is_up = quote.get("is_up")
        is_up = bool(raw_is_up) if raw_is_up is not None else pct >= 0
        direction = "up" if is_up else "down"
        arrow = "▲" if is_up else "▼"
        moves.append(
            f'<span class="overlay-market__move overlay-market__move--{direction}">{arrow}{abs(pct):.2f}</span>'
        )
        # Tooltip names follow the same label mode as the bar, so a display configured for
        # bare symbols doesn't get long fund names smuggled back in via the pill.
        name = _ticker_display_label(quote, theme.ticker_label_mode)
        described.append(f"{name} {direction} {abs(pct):.2f}%")
    if not moves:
        return ""
    icon = ICON_MAP.get("market", "&#9679;")
    detail = html_escape(f"Markets: {', '.join(described)}", quote=True)
    return (
        f'<span class="overlay-badge overlay-badge--market" aria-label="{detail}" title="{detail}">'
        f'<span class="overlay-badge__icon" aria-hidden="true">{icon}</span>'
        f"{''.join(moves)}"
        "</span>"
    )


def _build_speaker_pill(snapshot: OverlaySnapshot) -> str:
    """Badge shown only while the configured speaker is unreachable.

    Deliberately one-sided: there is no "speaker OK" badge, because the healthy state
    is the overwhelmingly common one and a permanent green pill would train everyone
    to stop reading the bar. This appears only when the room has gone silent for a
    reason a person can fix, and says which fix — power-cycle vs. reseat the cable.
    """
    speaker = snapshot.speaker_offline
    if not speaker:
        return ""
    name = str(speaker.get("name") or "Speaker").strip() or "Speaker"
    kind = str(speaker.get("kind") or "bluetooth")
    if kind == "wired":
        label = "Speaker unplugged"
        detail = f"{name} is not connected — check the speaker's USB and power cables."
    else:
        label = f"{name} offline"
        detail = f'Bluetooth speaker "{name}" is not connected — power-cycle the speaker to restore audio.'
    icon = ICON_MAP.get("speaker_off", "&#9679;")
    safe_label = html_escape(label)
    safe_detail = html_escape(detail, quote=True)
    return (
        f'<span class="overlay-badge overlay-badge--speaker-offline" '
        f'aria-label="{safe_detail}" title="{safe_detail}">'
        f'<span class="overlay-badge__icon" aria-hidden="true">{icon}</span>'
        f"<span>{safe_label}</span>"
        "</span>"
    )


def _build_network_pill(network: dict[str, Any] | None) -> str:
    """Always-on connectivity pill: WiFi bars plus an Ethernet dot.

    The one badge on this bar that is shown in its healthy state, and that is the
    point of it. Every other pill here appears only when something is wrong, which
    works because the thing it reports on is otherwise invisible. Connectivity is the
    opposite: it degrades gradually, and the useful reading is the *trend* — a display
    that normally sits at four bars and is now at two has a problem worth chasing
    before it drops off the network entirely and takes the overlay with it. You cannot
    see that from a pill that only appears at zero.

    Ethernet gets three states rather than two. Green is a working cable; red is a
    cable that is plugged in and has stopped working (carrier but no address); grey is
    no cable, which is the normal, permanent condition of every kiosk in this fleet.
    Painting that grey case red would put a fault indicator on four displays forever
    and spend the pill's credibility on nothing.
    """
    if not network:
        return ""
    wifi_present = bool(network.get("wifi_present"))
    ethernet_state = str(network.get("ethernet") or "none")
    if not wifi_present and ethernet_state == "none":
        # Nothing to draw. A device with neither interface is not a state anyone needs
        # a pill for; it is a device that isn't on the network at all, and the overlay
        # it would be drawn on could not have loaded.
        return ""

    bars = network.get("bars")
    bars = bars if isinstance(bars, int) else None
    wifi_linked = bool(network.get("wifi_up")) and bars is not None
    ssid = str(network.get("ssid") or "").strip()
    dbm = network.get("dbm")

    segments: list[str] = []
    if wifi_present:
        filled = bars or 0
        rungs = "".join(
            f'<span class="overlay-network__bar'
            f'{" overlay-network__bar--on" if wifi_linked and index <= filled else ""}"></span>'
            for index in range(1, 5)
        )
        wifi_classes = ["overlay-network__wifi"]
        if not wifi_linked:
            wifi_classes.append("overlay-network__wifi--off")
        elif filled <= 1:
            wifi_classes.append("overlay-network__wifi--weak")
        slash = '<span class="overlay-network__slash" aria-hidden="true"></span>' if not wifi_linked else ""
        segments.append(f'<span class="{" ".join(wifi_classes)}" aria-hidden="true">{rungs}{slash}</span>')
    if ethernet_state != "none":
        segments.append(
            f'<span class="overlay-network__eth overlay-network__eth--{html_escape(ethernet_state, quote=True)}"'
            f' aria-hidden="true"></span>'
        )

    if not wifi_present:
        wifi_text = "No WiFi adapter"
    elif not wifi_linked:
        wifi_text = "WiFi disconnected"
    else:
        where = f' to "{ssid}"' if ssid else ""
        strength = f" at {dbm} dBm" if isinstance(dbm, int) else ""
        wifi_text = f"WiFi {bars}/4{where}{strength}"
    ethernet_text = {
        "up": "Ethernet connected",
        "down": "Ethernet cable plugged in but not working",
        "absent": "no Ethernet cable",
    }.get(ethernet_state, "")
    detail = wifi_text if not ethernet_text else f"{wifi_text}, {ethernet_text}"
    safe_detail = html_escape(detail, quote=True)

    classes = ["overlay-badge", "overlay-badge--network"]
    if wifi_present and not wifi_linked:
        classes.append("overlay-badge--network-offline")
    return (
        f'<span class="{" ".join(classes)}" role="button" tabindex="0"'
        f' data-badge-action="show_network"'
        f' aria-label="{safe_detail}" title="{safe_detail}">'
        f"{''.join(segments)}"
        "</span>"
    )


def _parse_alert_time(raw: Any) -> datetime | None:
    """Parse an NWS ISO-8601 timestamp, keeping the offset the issuing office sent.

    That offset is the alert area's local time, which is the only reading that makes
    sense on a kiosk hanging on a wall in that area — no conversion needed or wanted.
    """
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _format_alert_time(when: datetime, verb: str, *, hour12: bool) -> str:
    now = datetime.now(when.tzinfo) if when.tzinfo else datetime.now()
    time_format = "%-I:%M %p" if hour12 else "%H:%M"
    if when.date() == now.date():
        return f"{verb} {when.strftime(time_format)}"
    return f"{verb} {when.strftime('%a')} {when.strftime(time_format)}"


def _format_alert_until(alert: dict[str, Any], *, hour12: bool = True) -> str:
    """Short time phrase for an alert, or "" if NWS gave no usable time at all.

    Three cases, each with its own verb, because they are three different promises:
    - "from ..." when the alert hasn't started yet. NWS keeps not-yet-effective products in
      the active feed, and captioning one "until Sat 17:00" would put an end time on the
      wall for weather that hasn't begun.
    - "until ..." from `ends`, when the weather is expected to stop.
    - "expires ..." from `expires`, for the short-fuse products (Special Weather Statements
      especially) that carry no `ends`. That is when the bulletin lapses, not when the
      weather does, and saying which one is on screen keeps the display honest.
    """
    onset = _parse_alert_time(alert.get("onset"))
    if onset is not None:
        now = datetime.now(onset.tzinfo) if onset.tzinfo else datetime.now()
        if onset > now:
            return _format_alert_time(onset, "from", hour12=hour12)
    ends = _parse_alert_time(alert.get("ends"))
    if ends is not None:
        return _format_alert_time(ends, "until", hour12=hour12)
    expires = _parse_alert_time(alert.get("expires"))
    if expires is not None:
        return _format_alert_time(expires, "expires", hour12=hour12)
    return ""


def _weather_alert_label(alert: dict[str, Any]) -> str:
    return str(alert.get("event") or "Weather alert").strip() or "Weather alert"


# NWS writes the "what is actually going to happen" line four different ways depending on
# which desk issued the product, so pulling a descriptor out means trying each in turn.
# Counts below are from one nationwide sample of 259 active alerts.
#
#   WHAT...        the modern watch/warning/advisory format          (128 of 259)
#   HAZARD...      the convective format (thunderstorm, tornado)     (2, but the ones
#                                                                     that matter most)
#   * WINDS...     star-bulleted fields, used by the fire-weather desks
#   .TODAY...      the marine period line, used by coastal forecasts
#
# Anything else — free-prose Air Quality Alerts, tropical headlines in block capitals —
# has no machine-readable descriptor, and those get the event name alone rather than a
# mangled guess.
_DETAIL_TAGS = ("WHAT...", "HAZARD...")
# Bookkeeping bullets, not weather. "Timing"/"When" would only repeat the until/from
# phrase already on the row, and the rest push the useful bullet off the banner.
_BULLET_SKIP = {
    "affected area",
    "changes",
    "where",
    "when",
    "timing",
    "impacts",
    "impact",
    "view",
    "additional details",
    "precautionary/preparedness actions",
}
# Bullets whose label adds nothing: "What: Dangerous rip currents expected" reads worse
# than "Dangerous rip currents expected", and the label costs a third of the row.
_BULLET_BARE = {"what", "hazard"}
_BULLET_RE = re.compile(r"^\*\s*([A-Za-z][A-Za-z /]{2,30})\.\.\.\s*(.+)$", re.DOTALL)
# ".TODAY...W wind 25 kt. Seas 10 ft." — the first period of a coastal waters forecast.
_PERIOD_RE = re.compile(r"^\.([A-Z][A-Z0-9 ]*)\.\.\.\s*(.*)$")
# Roomy enough for the real ones ("Dangerously hot conditions with temperatures up to
# 112" is 63) and tight enough to stay a glanceable phrase rather than a paragraph.
_DETAIL_MAX_CHARS = 70
_SENTENCE_END_RE = re.compile(r"(?<=[.!?])\s+")


def _tidy_detail(text: str) -> str:
    """First sentence only, trimmed — or "" if even that is too long to be glanceable.

    Bailing out beats truncating. This is a caption read from across a room, and half a
    sentence trailing into an ellipsis costs a reader more than the event name alone. Plenty
    of products have no short way to say what they are, and those simply don't get a caption.
    """
    collapsed = " ".join(text.split()).strip()
    if not collapsed:
        return ""
    detail = _SENTENCE_END_RE.split(collapsed)[0].strip().rstrip(".")
    if not detail or len(detail) > _DETAIL_MAX_CHARS:
        return ""
    return detail


def _detail_from_tags(paragraphs: list[str]) -> str:
    for tag in _DETAIL_TAGS:
        for paragraph in paragraphs:
            if paragraph.startswith(tag):
                detail = _tidy_detail(paragraph[len(tag) :])
                if detail:
                    return detail
    return ""


def _detail_from_bullets(paragraphs: list[str]) -> str:
    """First substantive "* LABEL...value" bullet, rendered as "Label: value"."""
    for paragraph in paragraphs:
        match = _BULLET_RE.match(paragraph)
        if not match:
            continue
        label = " ".join(match.group(1).split()).strip()
        if label.lower() in _BULLET_SKIP:
            continue
        value = _tidy_detail(match.group(2))
        if not value:
            continue
        if label.lower() in _BULLET_BARE:
            return value
        # Budget the label into the same row, so "Winds: ..." can't push past one line.
        return _tidy_detail(f"{label.title()}: {value}")
    return ""


def _detail_from_marine_period(description: str) -> str:
    """The first period of a coastal waters forecast (".TODAY...W wind 25 kt. Seas 10 ft.").

    Read off raw lines rather than paragraphs: the period lines run consecutively with no
    blank line between them, so paragraph-joining would glue the whole week into one string.
    A single period's text can still wrap, so continuation lines are gathered until the next
    period starts.
    """
    collected: list[str] = []
    for line in (description or "").split("\n"):
        match = _PERIOD_RE.match(line.strip())
        if match:
            if collected:
                break
            collected.append(match.group(2))
        elif collected:
            if not line.strip():
                break
            collected.append(line.strip())
    return _tidy_detail(" ".join(collected))


def _weather_alert_detail(alert: dict[str, Any]) -> str:
    """One line saying what the alert is actually about, or "" when NWS gave nothing usable.

    "Small Craft Advisory" or "Special Weather Statement" alone tells a passing reader
    nothing; "Wind gusts up to 40 mph" is the part worth reading from across the room.
    Only structured fields are used — falling back to the first sentence of the prose would
    put "At 1121 AM EDT, Doppler radar was tracking storms along a line extending from..."
    on the banner, which is worse than saying nothing.
    """
    description = str(alert.get("description") or "")
    paragraphs = _nws_paragraphs(description)
    return _detail_from_tags(paragraphs) or _detail_from_bullets(paragraphs) or _detail_from_marine_period(description)


def _banner_worthy_alerts(snapshot: OverlaySnapshot, theme: OverlayTheme) -> list[dict[str, Any]]:
    """Active alerts that currently warrant a banner, most urgent first.

    The three modes (always / never / timed window) all live in banner_active, so this
    must not second-guess the minutes value — BANNER_ALWAYS is negative on purpose.
    """
    minutes = int(theme.weather_alert_banner_minutes)
    return [
        item
        for item in (snapshot.weather_alerts or ())
        if isinstance(item, dict) and banner_active(item, banner_minutes=minutes)
    ]


def _build_weather_alert_pill(snapshot: OverlaySnapshot, theme: OverlayTheme) -> str:
    """Badge carrying the active NWS alerts once their banner has retired.

    One-sided like the speaker badge: there is no "no alerts" pill, because the quiet
    state is the normal one. The pill names the most urgent alert and counts the rest,
    rather than listing them, because badge space is scarce and the card behind the tap
    has room for all of them.
    """
    alerts = [item for item in (snapshot.weather_alerts or ()) if isinstance(item, dict)]
    if not alerts:
        return ""
    # The banner already says all of this, louder and with the hazard spelled out. Showing
    # both at once is just the same sentence twice; the pill's job starts when the banner
    # retires and the alert still has days to run.
    if _banner_worthy_alerts(snapshot, theme):
        return ""
    primary = alerts[0]
    tier = str(primary.get("tier") or "statement").strip().lower()
    if tier not in TIER_RANK:
        tier = "statement"
    label = _weather_alert_label(primary)
    if len(alerts) > 1:
        label = f"{label} +{len(alerts) - 1}"
    described = ", ".join(_weather_alert_label(item) for item in alerts)
    detail = html_escape(f"Weather alerts: {described}", quote=True)
    icon = ICON_MAP.get("weather_alert", "&#9679;")
    return (
        f'<span class="overlay-badge overlay-badge--weather-alert overlay-badge--weather-alert-{tier}" '
        f'role="button" tabindex="0" data-badge-action="show_weather_alerts" '
        f'data-alert-index="0" aria-label="{detail}" title="{detail}">'
        f'<span class="overlay-badge__icon" aria-hidden="true">{icon}</span>'
        f"<span>{html_escape(label)}</span>"
        "</span>"
    )


def _build_weather_alert_banner(snapshot: OverlaySnapshot, theme: OverlayTheme, *, hour12: bool = True) -> str:
    """The alert strip above the notification bar.

    Shows one alert at a time and, when several are active, rotates through them every
    PULSE_WEATHER_ALERTS_ROTATE_SECONDS — a stacked banner per alert would be the
    takeover this design exists to avoid, and cramming three event names onto one row
    makes all three unreadable. Every alert is rendered; JS toggles which is visible (see
    rotateAlertBanners in overlay.js), so the rotation costs no server round trips and
    keeps working between overlay refreshes.

    Rotation covers ALL active alerts, not just the banner-worthy ones, so the "n of N"
    counter is honest about how many there are.
    """
    if not _banner_worthy_alerts(snapshot, theme):
        return ""
    alerts = [item for item in (snapshot.weather_alerts or ()) if isinstance(item, dict)]
    if not alerts:
        return ""
    total = len(alerts)
    rotate_seconds = max(0, int(theme.weather_alert_rotate_seconds or 0))
    # With rotation off there is no way to reach the others from the strip, so only the
    # most urgent renders — the counter still says how many the card behind it holds.
    visible = alerts if rotate_seconds > 0 else alerts[:1]
    banners = [
        _render_weather_alert_banner(alert, position=index, total=total, hidden=index > 0, hour12=hour12)
        for index, alert in enumerate(visible)
    ]
    rotate_attr = f' data-alert-rotate="{rotate_seconds}"' if rotate_seconds > 0 and len(banners) > 1 else ""
    return f'<div class="overlay-weather-banners"{rotate_attr}>' + "".join(banners) + "</div>"


def _render_weather_alert_banner(
    alert: dict[str, Any],
    *,
    position: int,
    total: int,
    hidden: bool,
    hour12: bool,
) -> str:
    tier = str(alert.get("tier") or "statement").strip().lower()
    if tier not in TIER_RANK:
        tier = "statement"
    label = html_escape(_weather_alert_label(alert))
    until = _format_alert_until(alert, hour12=hour12)
    until_html = f'<span class="overlay-weather-banner__until">{html_escape(until)}</span>' if until else ""
    detail = _weather_alert_detail(alert)
    detail_html = f'<span class="overlay-weather-banner__detail">{html_escape(detail)}</span>' if detail else ""
    # "2 of 3" rather than "+2": with the strip rotating, a position reads as a place in a
    # sequence, which is what it is, and it tells you the rotation isn't stuck.
    count_html = f'<span class="overlay-weather-banner__count">{position + 1} of {total}</span>' if total > 1 else ""
    classes = ["overlay-weather-banner", f"overlay-weather-banner--{tier}"]
    if hidden:
        classes.append("overlay-weather-banner--hidden")
    icon = ICON_MAP.get("weather_alert", "&#9679;")
    return (
        f'<div class="{" ".join(classes)}" '
        f'role="button" tabindex="0" data-badge-action="show_weather_alerts" '
        f'data-alert-index="{position}">'
        f'<span class="overlay-weather-banner__icon" aria-hidden="true">{icon}</span>'
        f'<span class="overlay-weather-banner__event">{label}</span>'
        f"{count_html}{detail_html}{until_html}"
        "</div>"
    )


def render_overlay_html(
    snapshot: OverlaySnapshot,
    theme: OverlayTheme,
    *,
    clock_hour12: bool = True,
    clock_date_format: str = DEFAULT_CLOCK_DATE_FORMAT,
    stop_endpoint: str | None = None,
    info_endpoint: str | None = None,
    sleep_wake_endpoint: str | None = None,
) -> str:
    """Render the overlay snapshot into an HTML document."""

    cells: dict[str, list[str]] = {cell: [] for cell in CELL_ORDER}
    occupied_cells: set[str] = set()

    def _add_card(cell: str, markup: str) -> None:
        cells[cell].append(markup)
        occupied_cells.add(cell)

    for cell, card in _build_clock_card(snapshot):
        _add_card(cell, card)
    for cell, card in _build_timer_cards(snapshot):
        _add_card(cell, card)
    for cell, card in _build_active_event_cards(snapshot, occupied_cells):
        _add_card(cell, card)
    now_playing_card = _build_now_playing_card(snapshot)
    if now_playing_card and now_playing_card[0] not in occupied_cells:
        _add_card(now_playing_card[0], now_playing_card[1])

    info_card_markup = ""
    if snapshot.info_card:
        candidate = _build_info_overlay(snapshot, hour12=clock_hour12)
        if candidate:
            # Clear blocked cells before rendering to prevent visual artifacts
            for cell in INFO_CARD_BLOCKED_CELLS:
                cells[cell] = []
                occupied_cells.add(cell)
            info_card_markup = candidate

    # Only render cells that have content to avoid empty cell artifacts
    grid_markup = "".join(
        f'<div class="overlay-cell cell-{cell}" data-cell="{cell}">{"".join(cards)}</div>'
        for cell, cards in cells.items()
        if cards  # Only render cells with actual content
    )
    if info_card_markup:
        grid_markup += info_card_markup

    notification_html = _build_notification_bar(snapshot, theme) if theme.show_notification_bar else ""
    # Rendered above the notification bar rather than inside it: the banner is the one
    # element allowed to claim a full row, and only for its first few minutes.
    alert_banner_html = _build_weather_alert_banner(snapshot, theme, hour12=clock_hour12)

    ticker_html = _build_ticker_bar(snapshot, theme) if theme.show_ticker else ""
    root_class = "overlay-root overlay-root--ticker" if ticker_html else "overlay-root"

    # Sleep mode is rendered unconditionally whenever it is configured and armed; which
    # side of the window the clock is on is decided in the browser. It has to be: the
    # document is re-rendered only when overlay CONTENT changes, so a server-side check
    # would sit on a stale answer until something unrelated happened to bump the version,
    # and 20:00 would arrive whenever it felt like it.
    sleep_html = ""
    sleep_attrs = ""
    sleep_wake_endpoint = sleep_wake_endpoint or "/overlay/sleep-wake"
    window = sleep_window(theme)
    if window:
        hold = _sleep_hold_reason(snapshot)
        sleep_html = _build_sleep_card(snapshot, hour12=clock_hour12)
        sleep_attrs = (
            f' data-sleep-start="{window[0]}"'
            f' data-sleep-end="{window[1]}"'
            f' data-sleep-wake-seconds="{max(0, theme.sleep_wake_seconds)}"'
        )
        if hold:
            sleep_attrs += f' data-sleep-hold="{html_escape(hold, quote=True)}"'
        # A wake still running at render time travels with the markup, so the new
        # document picks up where the old one left off instead of snapping to black.
        # Only forward a live one -- an expired deadline is noise in the DOM.
        if snapshot.sleep_wake_until > time.time():
            sleep_attrs += f' data-sleep-wake-until="{int(snapshot.sleep_wake_until * 1000)}"'
        if theme.sleep_wake_seconds > 0:
            sleep_attrs += f' data-sleep-wake-endpoint="{html_escape(sleep_wake_endpoint, quote=True)}"'

    stop_endpoint = stop_endpoint or "/overlay/stop"
    info_endpoint = info_endpoint or "/overlay/info-card"
    stop_endpoint_attr = html_escape(stop_endpoint, quote=True)
    info_endpoint_attr = html_escape(info_endpoint, quote=True)
    root_attrs = (
        f'id="pulse-overlay-root" '
        f'class="{root_class}" '
        f'data-version="{snapshot.version}" '
        f'data-generated-at="{int(snapshot.generated_at * 1000)}" '
        f'data-clock-hour12="{"true" if clock_hour12 else "false"}" '
        f'data-clock-date-format="{html_escape(resolve_clock_date_format(clock_date_format), quote=True)}" '
        f'data-stop-endpoint="{stop_endpoint_attr}" '
        f'data-info-endpoint="{info_endpoint_attr}"'
        f"{sleep_attrs}"
    )

    # Theme AFTER the static sheet, not before. Both blocks target :root with the same
    # specificity, so whichever comes last wins -- with the theme first, OVERLAY_CSS's
    # :root defaults silently overrode every configured colour and font on initial
    # render, and the display only recovered once the refresh loop copied the theme onto
    # documentElement's inline style. That loop now runs on every poll rather than only
    # on a content change, so it would recover within seconds -- but the FIRST paint
    # still comes from this block, and ordering it wrongly is a visible flash of the
    # wrong theme on every reload.
    css_block = f"{OVERLAY_CSS}\n{_theme_css(theme)}"
    html_document = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<style>
{css_block}
</style>
</head>
<body>
<div {root_attrs}>
{alert_banner_html}
{notification_html}
<div class="overlay-grid">
{grid_markup}
</div>
{ticker_html}
{sleep_html}
</div>
<script>
{OVERLAY_JS}
</script>
</body>
</html>
"""
    return html_document


def _theme_css(theme: OverlayTheme) -> str:
    """The :root block that carries the active theme, appended after the static sheet.

    Only what the theme actually changes is emitted. A theme that leaves a token alone
    is not listed here at all, so the stylesheet's own default applies -- which is why
    `original` emits nothing but the two font properties.

    The font properties are always emitted because the stylesheet deliberately does not
    declare them: they are the one part of the look assembled at runtime, from the
    theme's face and whatever the live picker has chosen over it.
    """
    # The FULL token set, not just this theme's overrides.
    #
    # The diff was the bug. The theme block is appended to the document's <style>, and
    # that <style> is baked at page load and never replaced -- only the --overlay-*
    # custom properties are copied across on a refresh. So "clear the inline properties
    # and fall back to the stylesheet default" is only true when the baked block happens
    # to be the stylesheet's own: switch to `terminal` on a kiosk, and every theme picked
    # afterwards inherited its square pills and its flat panel from a frozen copy of
    # terminal's :root, until the page next reloaded.
    #
    # Emitting everything makes the block self-contained: whatever is baked in, applying
    # this set fully determines the look. Theme definitions stay diffs -- that is what
    # keeps them writable -- but what goes over the wire is resolved. It costs about 2KB
    # per poll, against the base64 weather icons already in the same document.
    tokens = {**STYLE_TOKEN_DEFAULTS, **resolve_theme(theme.name)}

    # Per-device overrides, applied over the theme rather than merged into it, so the
    # theme definition stays the thing you read to know what a theme looks like.
    if theme.accent_color:
        tokens["--overlay-accent-color"] = theme.accent_color

    font_stack = theme.font_family or tokens.get("--overlay-font-family") or DEFAULT_FONT_STACK
    tokens["--overlay-font-family"] = font_stack
    # An explicit clock pick, else the theme's clock face, else the overlay font. The
    # clock is the one element rendered at 100px+, where a face chosen to stay legible
    # in a 14px badge often reads badly, so a theme may name it separately.
    tokens["--overlay-clock-font-family"] = (
        theme.clock_font_family or tokens.get("--overlay-clock-font-family") or font_stack
    )

    declarations = "".join(f"  {name}: {value};\n" for name, value in tokens.items())
    return f":root {{\n{declarations}}}"


def _build_clock_card(snapshot: OverlaySnapshot) -> list[tuple[str, str]]:
    clocks = snapshot.clocks or ()
    if not clocks:
        return []
    # Only support single clock
    clock = clocks[0]
    tz_attr = clock.timezone or ""
    label = html_escape(clock.label or "Clock") + _outdoor_weather_markup(snapshot.outdoor_weather)
    tz_attr_escaped = html_escape(tz_attr, quote=True)
    card = f"""
<div class="overlay-card overlay-card--clock" data-clock data-tz="{tz_attr_escaped}">
  <div class="overlay-card__title">{label}</div>
  <div class="overlay-clock__time" data-clock-time>--:--</div>
  <div class="overlay-clock__date" data-clock-date></div>
</div>
""".strip()
    return [(CLOCK_POSITION, card)]


def _outdoor_weather_markup(reading: dict[str, Any] | None) -> str:
    """ " · ☀️ 44°F · Clear" for the clock's title row, or "" when there is no reading.

    It rides in the title row rather than on a line of its own on purpose: the clock card
    may only grow upward, because the stock ticker can sit directly beneath it, and the
    clock cell is top-anchored, so any added line would push the time and date down.
    """
    if not reading:
        return ""
    temp = reading.get("temp")
    if not isinstance(temp, (int, float)) or isinstance(temp, bool):
        return ""
    sep = '<span class="overlay-clock__weather-sep" aria-hidden="true">\u00b7</span>'
    unit = html_escape(str(reading.get("unit") or ""))
    icon = html_escape(str(reading.get("icon") or ""))
    condition = html_escape(str(reading.get("condition") or ""))
    parts = f"{icon} {round(temp)}\u00b0{unit}" if icon else f"{round(temp)}\u00b0{unit}"
    if condition:
        parts += f" {sep} {condition}"
    return f' {sep} <span class="overlay-clock__weather" data-clock-weather>{parts}</span>'


def _build_timer_cards(snapshot: OverlaySnapshot) -> list[tuple[str, str]]:
    entries = _extract_active_timers(snapshot)
    if not entries:
        return []
    count = min(len(entries), max(TIMER_POSITION_MAP))
    positions = TIMER_POSITION_MAP.get(count, TIMER_POSITION_MAP[max(TIMER_POSITION_MAP)])
    cards: list[tuple[str, str]] = []
    for idx, entry in enumerate(entries[: len(positions)]):
        position = positions[idx]
        label = html_escape(entry["label"])
        target_ms = int(entry["target"] * 1000)
        event_id = entry.get("id")
        cancel_button = ""
        if event_id:
            event_id_escaped = html_escape(str(event_id), quote=True)
            # Material Design close/X icon path
            x_path = (
                "M19 6.41L17.59 5 12 10.59 6.41 5 5 6.41 10.59 12 5 17.59 6.41 19 12 13.41 17.59 19 19 17.59 13.41 12z"
            )
            cancel_button = (
                f'<button class="overlay-timer__cancel" data-stop-timer '
                f'data-event-id="{event_id_escaped}" aria-label="Cancel timer">'
                f'<svg viewBox="0 0 24 24" fill="currentColor"><path d="{x_path}"/></svg>'
                f"</button>"
            )
        event_id_attr = html_escape(str(event_id), quote=True) if event_id else ""
        card = f"""
<div class="overlay-card overlay-card--alert overlay-card--timer" data-timer data-target-ms="{target_ms}"\
 data-event-id="{event_id_attr}">
  {cancel_button}
  <div class="overlay-card__title">{label}</div>
  <div class="overlay-timer__remaining" data-timer-remaining>00:00</div>
</div>
""".strip()
        cards.append((position, card))
    return cards


def _build_active_event_cards(snapshot: OverlaySnapshot, occupied_cells: set[str]) -> list[tuple[str, str]]:
    cards: list[tuple[str, str]] = []
    timer_positions = snapshot.timer_positions or {}
    ringing_cards: list[tuple[str, str | None]] = []
    if snapshot.active_alarm:
        ringing_cards.append((_build_alarm_ringing_card(snapshot.active_alarm), "center"))
    if snapshot.active_timer:
        event_data = snapshot.active_timer.get("event") if isinstance(snapshot.active_timer, dict) else None
        event_id = (
            str(event_data.get("id")) if isinstance(event_data, dict) and event_data.get("id") is not None else None
        )
        preferred_cell = timer_positions.get(event_id) if event_id else None
        ringing_cards.append((_build_timer_ringing_card(snapshot.active_timer), preferred_cell))
    if snapshot.active_reminder:
        label = _event_label(snapshot.active_reminder, default="Reminder")
        event_data = snapshot.active_reminder.get("event") if isinstance(snapshot.active_reminder, dict) else None
        event_id = event_data.get("id") if isinstance(event_data, dict) else None
        message = ""
        allow_delay = True
        button_label = "Complete"
        calendar_hint = None
        if isinstance(event_data, dict):
            metadata = event_data.get("metadata") or {}
            reminder_meta = metadata.get("reminder") if isinstance(metadata, dict) else None
            reminder_msg = reminder_meta.get("message") if isinstance(reminder_meta, dict) else None
            message = str(reminder_msg or event_data.get("label") or "Reminder")
            if isinstance(metadata, dict):
                calendar_hint = metadata.get("calendar")
        if isinstance(calendar_hint, dict):
            allow_delay = bool(calendar_hint.get("allow_delay", True))
            if not allow_delay:
                button_label = "OK"
        button_html = ""
        if event_id:
            event_id_escaped = html_escape(str(event_id), quote=True)
            primary_button = (
                f'<button class="overlay-button overlay-button--primary" '
                f'data-complete-reminder data-event-id="{event_id_escaped}">{button_label}</button>'
            )
            if allow_delay:
                button_html = (
                    f'<div class="overlay-reminder__actions">'
                    f"{primary_button}"
                    f'<div class="overlay-reminder__delays">'
                    f'<button class="overlay-button" data-delay-reminder data-delay-seconds="3600" '
                    f'data-event-id="{event_id_escaped}">+1h</button>'
                    f'<button class="overlay-button" data-delay-reminder data-delay-seconds="86400" '
                    f'data-event-id="{event_id_escaped}">+1d</button>'
                    f'<button class="overlay-button" data-delay-reminder data-delay-seconds="604800" '
                    f'data-event-id="{event_id_escaped}">+1w</button>'
                    f"</div></div>"
                )
            else:
                button_html = f'<div class="overlay-reminder__actions">{primary_button}</div>'
        body_text = html_escape(message or label)
        preferred_cells = ("top-center", "middle-right", "bottom-center")
        reminder_cell = _pick_available_cell(occupied_cells, preferred_cells, "top-center")
        occupied_cells.add(reminder_cell)
        cards.append(
            (
                reminder_cell,
                f"""
<div class="overlay-card overlay-card--alert overlay-card--reminder">
  <div class="overlay-card__title">{html_escape(label)}</div>
  <div class="overlay-card__body--reminder">{body_text}</div>
  {button_html}
</div>
""".strip(),
            )
        )
    ringing_layout = _allocate_ringing_cells(occupied_cells, [preferred for _, preferred in ringing_cards])
    for (card_html, _), target_cell in zip(ringing_cards, ringing_layout, strict=False):
        cards.append((target_cell, card_html))
        occupied_cells.add(target_cell)
    return cards


def _build_alarm_ringing_card(active_alarm: dict[str, Any]) -> str:
    state = str(active_alarm.get("state") or "").lower() if isinstance(active_alarm, dict) else ""
    if state == "pre_alarm":
        return _build_alarm_pre_warning_card(active_alarm)
    label = _event_label(active_alarm, default="Alarm ringing")
    event_data = active_alarm.get("event") if isinstance(active_alarm, dict) else None
    event_id = event_data.get("id") if isinstance(event_data, dict) else None
    button_html = ""
    if event_id:
        event_id_escaped = html_escape(str(event_id), quote=True)
        stop_button = (
            f'<button class="overlay-button overlay-button--primary" data-stop-timer '
            f'data-event-id="{event_id_escaped}">Stop</button>'
        )
        snooze_button = (
            f'<button class="overlay-button" data-snooze-alarm data-event-id="{event_id_escaped}" '
            f'data-snooze-minutes="5">Snooze 5 min</button>'
        )
        button_html = (
            f'<div class="overlay-card__actions overlay-card__actions--split">{stop_button}{snooze_button}</div>'
        )
    return f"""
<div class="overlay-card overlay-card--alert overlay-card--ringing">
  <div class="overlay-card__title">{html_escape(label)}</div>
  {button_html}
</div>
""".strip()


def _build_alarm_pre_warning_card(active_alarm: dict[str, Any]) -> str:
    label = _event_label(active_alarm, default="Alarm")
    event_data = active_alarm.get("event") if isinstance(active_alarm, dict) else None
    event_id = event_data.get("id") if isinstance(event_data, dict) else None
    minutes = active_alarm.get("minutes_until_fire") if isinstance(active_alarm, dict) else None
    try:
        minutes_int = int(minutes) if minutes is not None else 20
    except (TypeError, ValueError):
        minutes_int = 20
    alarm_time = ""
    if isinstance(event_data, dict):
        time_value = event_data.get("time")
        if time_value:
            alarm_time = str(time_value)
    title = f"Alarm in {minutes_int} min"
    if alarm_time:
        title = f"Alarm at {alarm_time} in {minutes_int} min"
    button_html = ""
    if event_id:
        event_id_escaped = html_escape(str(event_id), quote=True)
        dismiss_button = (
            f'<button class="overlay-button overlay-button--primary" data-dismiss-alarm '
            f'data-event-id="{event_id_escaped}">Dismiss alarm</button>'
        )
        keep_button = '<button class="overlay-button" data-keep-alarm>Keep alarm</button>'
        button_html = (
            f'<div class="overlay-card__actions overlay-card__actions--split">{dismiss_button}{keep_button}</div>'
        )
    return f"""
<div class="overlay-card overlay-card--alert overlay-card--pre-alarm">
  <div class="overlay-card__title">{html_escape(title)}</div>
  <div class="overlay-card__body">{html_escape(label)}</div>
  {button_html}
</div>
""".strip()


def _build_timer_ringing_card(active_timer: dict[str, Any]) -> str:
    label = _event_label(active_timer, default="Timer complete")
    event_data = active_timer.get("event") if isinstance(active_timer, dict) else None
    event_id = event_data.get("id") if isinstance(event_data, dict) else None
    button_html = ""
    if event_id:
        event_id_escaped = html_escape(str(event_id), quote=True)
        stop_button = (
            f'<button class="overlay-button overlay-button--primary" data-stop-timer '
            f'data-event-id="{event_id_escaped}">Stop</button>'
        )
        button_html = f'<div class="overlay-card__actions">{stop_button}</div>'
    return f"""
<div class="overlay-card overlay-card--alert overlay-card--ringing">
  <div class="overlay-card__title">{html_escape(label)}</div>
  {button_html}
</div>
""".strip()


def _allocate_ringing_cells(occupied_cells: set[str], preferred: list[str | None]) -> list[str]:
    count = len(preferred)
    if count <= 0:
        return []
    layouts = {
        1: ("center",),
        2: ("top-center", "bottom-center", "center"),
        3: ("top-center", "bottom-center", "center", "middle-right"),
    }
    fallback_order = list(
        layouts.get(
            count,
            (
                "top-center",
                "bottom-center",
                "center",
                "middle-right",
                "top-left",
                "top-right",
                "bottom-left",
                "bottom-right",
            ),
        )
    )
    assignments: list[str | None] = []
    occupied = set(occupied_cells)
    for pref in preferred:
        if pref and pref not in occupied:
            assignments.append(pref)
            occupied.add(pref)
        else:
            assignments.append(None)
    fallback_iter = iter(fallback_order)
    for idx, cell in enumerate(assignments):
        if cell:
            continue
        chosen = None
        while True:
            try:
                candidate = next(fallback_iter)
            except StopIteration:
                candidate = "center"
            if candidate == "center" or candidate not in occupied:
                chosen = candidate
                break
        assignments[idx] = chosen
        occupied.add(chosen)
    return [cell or "center" for cell in assignments]


def _build_now_playing_card(snapshot: OverlaySnapshot) -> tuple[str, str] | None:
    text = snapshot.now_playing.strip()
    if not text:
        return None
    body = html_escape(text)
    state = snapshot.now_playing_state
    is_playing = state == "playing"
    paused_class = " overlay-now-playing--paused" if state == "paused" else ""
    play_pause_icon = "\u2016" if is_playing else "\u25b6"
    play_pause_action = "media_pause" if is_playing else "media_play"
    play_pause_label = "Pause" if is_playing else "Play"
    btn = "overlay-now-playing__control"
    pri = f"{btn} {btn}--primary"
    controls = (
        f'<button class="{btn}" data-media-action="media_previous_track"'
        f' aria-label="Previous">\u25c0\u25c0</button>'
        f'<button class="{pri}" data-media-action="{play_pause_action}"'
        f' aria-label="{play_pause_label}">{play_pause_icon}</button>'
        f'<button class="{btn}" data-media-action="media_stop"'
        f' aria-label="Stop">\u25a0</button>'
        f'<button class="{btn}" data-media-action="media_next_track"'
        f' aria-label="Next">\u25b6\u25b6</button>'
    )
    image_html = ""
    image_uri = snapshot.now_playing_image.strip()
    if image_uri:
        safe_uri = html_escape(image_uri, quote=True)
        image_html = f'<img class="overlay-now-playing__art" src="{safe_uri}" alt="">'
    card = f"""
<div class="overlay-card overlay-card--ambient overlay-card--now-playing{paused_class}">
  <div class="overlay-card__title">Now Playing</div>
  <div class="overlay-now-playing__content">
    {image_html}
    <div class="overlay-now-playing__indicator" aria-hidden="true">
      <div class="overlay-now-playing__bar"></div>
      <div class="overlay-now-playing__bar"></div>
      <div class="overlay-now-playing__bar"></div>
      <div class="overlay-now-playing__bar"></div>
      <div class="overlay-now-playing__bar"></div>
    </div>
    <div class="overlay-now-playing__body">{body}</div>
  </div>
  <div class="overlay-now-playing__controls">{controls}</div>
</div>
""".strip()
    return "bottom-right", card


def parse_sleep_time(raw: str | None) -> int | None:
    """Minutes past midnight for an "HH:MM" string, or None when unusable.

    Also accepts "8:00" and "20.00" because both turn up in hand-edited configs.
    """
    text = str(raw or "").strip().replace(".", ":")
    if not text:
        return None
    parts = text.split(":")
    if len(parts) != 2:
        return None
    try:
        hour = int(parts[0])
        minute = int(parts[1])
    except ValueError:
        return None
    if not (0 <= hour <= 23) or not (0 <= minute <= 59):
        return None
    return hour * 60 + minute


def sleep_window(theme: OverlayTheme) -> tuple[int, int] | None:
    """The configured window as (start, end) minutes, or None when sleep mode is off.

    A window that starts and ends at the same minute is treated as unconfigured rather
    than as "all day": a 24-hour black screen is never what someone meant to type, and
    a kiosk that blanks forever with no way back is an expensive mistake to debug on a
    wall-mounted Pi.
    """
    start = parse_sleep_time(theme.sleep_start)
    end = parse_sleep_time(theme.sleep_end)
    if start is None or end is None or start == end:
        return None
    return start, end


def _sleep_hold_reason(snapshot: OverlaySnapshot) -> str:
    """Why the overlay should stay awake despite being inside the sleep window.

    These are the three things worth lighting a dark room for: an alarm actually
    going off, a timer the user deliberately started before bed, and a weather alert
    (where waking someone is the entire point of the feature).
    """
    if snapshot.active_alarm:
        return "alarm"
    if _extract_active_timers(snapshot):
        return "timer"
    if snapshot.weather_alerts:
        return "weather"
    return ""


def _build_sleep_card(snapshot: OverlaySnapshot, *, hour12: bool) -> str:
    """The centred clock shown while sleeping.

    Carries `data-clock` so the existing tick in overlay.js fills the time and date for
    free -- there is no second clock implementation to keep in step with the first.
    """
    clocks = snapshot.clocks or ()
    tz_attr = html_escape((clocks[0].timezone if clocks else "") or "", quote=True)
    alarm_html = ""
    upcoming = _filter_upcoming_alarms(snapshot.alarms)
    if upcoming:
        # Only the next one. A list of alarms is a thing to read; this is a thing to
        # confirm at a glance from across a dark room.
        phrase = _format_alarm_time_phrase(upcoming[0], hour12=hour12)
        if phrase and phrase != "—":
            # The word, not the bell emoji the notification bar uses. Colour emoji are
            # rendered by the font in full colour, which puts a bright spot on a screen
            # whose entire job is to not be bright.
            alarm_html = f'<div class="overlay-sleep__alarm">Alarm {html_escape(phrase)}</div>'
    return f"""
<div class="overlay-sleep" data-sleep-card data-clock data-tz="{tz_attr}" aria-hidden="true">
  <div class="overlay-sleep__time" data-clock-time>--:--</div>
  <div class="overlay-sleep__date" data-clock-date></div>
  {alarm_html}
</div>
""".strip()


def _build_notification_bar(snapshot: OverlaySnapshot, theme: OverlayTheme) -> str:
    badges: list[str] = []
    # Leftmost, ahead of even Help: it is the only pill that is shown in its healthy
    # state, so it needs a fixed home on the bar. Anywhere further right and it would
    # slide sideways every time an alarm or a weather alert appears, which is exactly
    # the kind of movement that stops a permanent indicator from being readable at a
    # glance. Pinned first, it is always in the same place.
    network_pill = _build_network_pill(snapshot.network)
    if network_pill:
        badges.append(network_pill)
    badges.append(_render_badge("help", "Help"))
    badges.append(_render_badge("config", "Config"))
    # First of the status pills, ahead of even the speaker badge: nothing else on this bar
    # can be a tornado warning, and if only one pill gets read at a glance it should be this.
    alert_pill = _build_weather_alert_pill(snapshot, theme)
    if alert_pill:
        badges.append(alert_pill)
    # Ahead of the alarm/timer badges on purpose: a speaker that is off doesn't just
    # mean no music, it means the alarm sitting next to it won't be heard either. If
    # anything on this bar deserves to be read first, it's this.
    speaker_pill = _build_speaker_pill(snapshot)
    if speaker_pill:
        badges.append(speaker_pill)
    upcoming = _filter_upcoming_alarms(snapshot.alarms)
    if snapshot.active_alarm:
        badges.append(_render_badge("alarm_ringing", "Alarm ringing"))
    elif upcoming:
        count = len(upcoming)
        label = f"{count} alarm{'s' if count != 1 else ''}"
        badges.append(_render_badge("alarm", label))
    active_timers = _extract_active_timers(snapshot)
    if active_timers:
        count = len(active_timers)
        label = f"{count} timer{'s' if count != 1 else ''}"
        badges.append(_render_badge("timer", label))
    reminders = _filter_upcoming_reminders(snapshot.reminders)
    # No pill while a reminder is ringing: the full-screen reminder card is already
    # impossible to miss, so a "Reminder active" pill only spent header space.
    if not snapshot.active_reminder and reminders:
        count = len(reminders)
        label = f"{count} reminder{'s' if count != 1 else ''}"
        badges.append(_render_badge("reminder", label))
    calendar_events = tuple(snapshot.calendar_events or ())
    if calendar_events:
        count = len(calendar_events)
        label = f"{count} calendar event{'s' if count != 1 else ''}"
        badges.append(_render_badge("calendar", label))
    if snapshot.update_available:
        badges.append(_render_badge("update", "Update available"))
    if theme.show_ticker:
        # Least urgent of the informational badges, so it sits after the time-critical
        # ones and just before the earmuffs toggle.
        market_pill = _build_market_pill(snapshot, theme)
        if market_pill:
            badges.append(market_pill)
    badges.append(_render_earmuffs_badge(snapshot.earmuffs_enabled))
    classes = ["overlay-notification-bar"]
    if not badges:
        classes.append("overlay-notification-bar--empty")
    class_attr = " ".join(classes)
    content = "".join(badges)
    return f'<div class="{class_attr}">{content}</div>'


def _build_info_overlay(snapshot: OverlaySnapshot, *, hour12: bool = True) -> str:
    card = snapshot.info_card or {}
    card_type = str(card.get("type") or "").lower()
    if card_type == "help":
        return _build_help_info_overlay()
    if card_type == "alarms":
        return _build_alarm_info_overlay(snapshot, card)
    if card_type == "reminders":
        return _build_reminder_info_overlay(snapshot, card)
    if card_type == "calendar":
        return _build_calendar_info_overlay(snapshot, card)
    if card_type == "weather":
        return _build_weather_info_overlay(snapshot, card)
    if card_type == "weather_alerts":
        return _build_weather_alerts_info_overlay(snapshot, card, hour12=hour12)
    if card_type == "update":
        return _build_update_info_overlay(snapshot, card)
    if card_type == "lights":
        return _build_lights_info_overlay(card)
    if card_type == "routines":
        return _build_routines_info_overlay(card)
    if card_type == "health":
        return _build_health_info_overlay(card)
    if card_type == "network":
        return _build_network_info_overlay(snapshot)
    if card_type == "config":
        return _build_config_info_overlay()
    if card_type == "device_controls":
        return _build_device_controls_info_overlay(card)
    if card_type == "sounds":
        return _build_sounds_info_overlay(card)
    text = str(card.get("text") or "").strip()
    if not text:
        return ""
    title = str(card.get("title") or "").strip()
    category = str(card.get("category") or "").strip()
    label = title or category.title() or "Assistant"
    safe_label = html_escape(label)
    safe_text = _format_info_text(text)
    return f"""
<div class="overlay-card overlay-info-card">
  <div class="overlay-info-card__header">
    <div class="overlay-info-card__title">{safe_label}</div>
    <button class="overlay-info-card__close" data-info-card-close aria-label="Close info card">&times;</button>
  </div>
  <div class="overlay-info-card__text">{safe_text}</div>
</div>
""".strip()


def _build_alarm_info_overlay(snapshot: OverlaySnapshot, card: dict[str, Any]) -> str:
    payload_alarms = card.get("alarms")
    if isinstance(payload_alarms, list) and payload_alarms:
        alarms: Iterable[dict[str, Any]] = tuple(item for item in payload_alarms if isinstance(item, dict))
    else:
        alarms = snapshot.alarms or ()
    schedule_meta = snapshot.schedule_snapshot or {}
    paused_dates = set(schedule_meta.get("paused_dates") or [])
    enabled_dates_dict = schedule_meta.get("enabled_dates") or {}  # dict[str, list[str]] of date -> alarm_ids
    effective_paused = set(schedule_meta.get("effective_skip_dates") or paused_dates)
    skip_weekdays = {int(day) % 7 for day in schedule_meta.get("skip_weekdays") or []}
    entries = _format_alarm_info_entries(alarms)
    title = str(card.get("title") or "Alarms").strip() or "Alarms"
    subtitle = card.get("text") or "Use the buttons to pause, resume, or delete an alarm."
    safe_title = html_escape(title)
    safe_subtitle = html_escape(subtitle)
    if not entries:
        body = '<div class="overlay-info-card__empty">No alarms scheduled.</div>'
    else:
        body_rows = []
        for entry in entries:
            raw_label = entry["label"]
            label = html_escape(raw_label)
            meta = html_escape(entry["meta"])
            delete_id = html_escape(entry["id"], quote=True)
            status = entry.get("status")
            if status == "active":
                status_text = "Active"
            elif status == "paused":
                status_text = "Paused"
            else:
                status_text = ""
            status_html = f'<span class="overlay-info-card__alarm-status">{status_text}</span>' if status_text else ""
            toggle_action = "resume" if status == "paused" else "pause"
            toggle_label = "Resume" if toggle_action == "resume" else "Pause"
            toggle_emoji = "▶️" if toggle_action == "resume" else "⏸️"
            aria_label = html_escape(raw_label, quote=True)

            # Get alarm data to compute fire times
            alarm_data = next((a for a in alarms if str(a.get("id")) == entry["id"]), None)
            fire_buttons_html = ""

            if alarm_data:
                is_paused_alarm = status == "paused"
                # Get all potential fire times based on repeat_days only
                fire_times = _compute_next_n_alarm_fires(alarm_data, 12)

                if fire_times:
                    fire_buttons = []

                    for fire_dt in fire_times:
                        date_str = fire_dt.date().isoformat()
                        label_date = fire_dt.strftime("%a %m/%d")

                        # Determine button state based on alarm type and current pause/enable state
                        if is_paused_alarm:
                            # For paused alarms: check if date is enabled for THIS alarm
                            alarm_ids = enabled_dates_dict.get(date_str, [])
                            will_fire = entry["id"] in alarm_ids
                            action_attr = "data-toggle-enable-day"
                        else:
                            # For active alarms: check if date is NOT in pause list
                            will_fire = date_str not in effective_paused and fire_dt.weekday() not in skip_weekdays
                            action_attr = "data-toggle-pause-day"

                        # Green if will fire, Red if won't fire
                        button_paused = not will_fire
                        emoji = "▶️" if button_paused else "⏸️"
                        aria = f"{'Enable' if button_paused else 'Disable'} alarm for {label_date}"

                        alarm_id_attr = (
                            f'data-alarm-id="{html_escape(entry["id"], quote=True)}"' if is_paused_alarm else ""
                        )
                        fire_buttons.append(
                            f'<button class="overlay-info-card__pause-day" '
                            f"{action_attr} "
                            f'data-date="{html_escape(date_str, quote=True)}" '
                            f"{alarm_id_attr} "
                            f'data-paused="{"true" if button_paused else "false"}"'
                            f' aria-label="{html_escape(aria, quote=True)}">'
                            f"{emoji} {html_escape(label_date)}</button>"
                        )

                    fire_buttons_html = (
                        '<div class="overlay-info-card__alarm-fire-times">' + "".join(fire_buttons) + "</div>"
                    )
                else:
                    # No valid fire times
                    fire_buttons_html = (
                        '<div class="overlay-info-card__alarm-fire-times">'
                        '<div style="font-size: 0.85rem; opacity: 0.7;">No scheduled fire times</div>'
                        "</div>"
                    )

            body_rows.append(
                f"""
  <div class="overlay-info-card__alarm">
    <div class="overlay-info-card__alarm-body">
      <div class="overlay-info-card__alarm-label">{label}</div>
      <div class="overlay-info-card__alarm-meta">{meta}{status_html}</div>
    </div>
    <div class="overlay-info-card__alarm-actions">
      <button class="overlay-info-card__alarm-toggle"
        data-toggle-alarm="{toggle_action}"
        data-event-id="{delete_id}"
        aria-label="{toggle_label} {aria_label}">{toggle_emoji}</button>
      <button class="overlay-info-card__alarm-delete"
        data-delete-alarm="{delete_id}"
        aria-label="Delete {aria_label}">🗑️</button>
    </div>
  </div>
  {fire_buttons_html}
                """.strip()
            )
        body = '<div class="overlay-info-card__alarm-list">' + "".join(body_rows) + "</div>"
    return f"""
<div class="overlay-card overlay-info-card overlay-info-card--reminders">
  <div class="overlay-info-card__header">
    <div>
      <div class="overlay-info-card__title">{safe_title}</div>
      <div class="overlay-info-card__subtitle">{safe_subtitle}</div>
    </div>
    <button class="overlay-info-card__close" data-info-card-close aria-label="Close alarms list">&times;</button>
  </div>
  <div class="overlay-info-card__body">
    {body}
  </div>
</div>
""".strip()


def _build_reminder_info_overlay(snapshot: OverlaySnapshot, card: dict[str, Any]) -> str:
    payload_reminders = card.get("reminders")
    if isinstance(payload_reminders, list) and payload_reminders:
        reminders: Iterable[dict[str, Any]] = tuple(item for item in payload_reminders if isinstance(item, dict))
    else:
        reminders = snapshot.reminders or ()
    entries = _format_reminder_info_entries(reminders)
    title = str(card.get("title") or "Reminders").strip() or "Reminders"
    subtitle = card.get("text") or "Complete or delete a reminder."
    safe_title = html_escape(title)
    safe_subtitle = html_escape(subtitle)
    if not entries:
        body = '<div class="overlay-info-card__empty">No reminders scheduled.</div>'
    else:
        body_rows = []
        for entry in entries:
            label = html_escape(entry["label"])
            meta = html_escape(entry["meta"])
            reminder_id = html_escape(entry["id"], quote=True)
            body_rows.append(
                f"""
  <div class="overlay-info-card__reminder">
    <div class="overlay-info-card__reminder-body">
      <div class="overlay-info-card__reminder-label">{label}</div>
      <div class="overlay-info-card__reminder-meta">{meta}</div>
    </div>
    <div class="overlay-info-card__reminder-actions">
      <button class="overlay-button overlay-button--small"
        data-complete-reminder data-event-id="{reminder_id}">Complete</button>
      <button class="overlay-info-card__alarm-delete"
        data-delete-reminder="{reminder_id}"
        aria-label="Delete {label}">🗑️</button>
    </div>
  </div>
                """.strip()
            )
        body = '<div class="overlay-info-card__alarm-list">' + "".join(body_rows) + "</div>"
    return f"""
<div class="overlay-card overlay-info-card overlay-info-card--alarms">
  <div class="overlay-info-card__header">
    <div>
      <div class="overlay-info-card__title">{safe_title}</div>
      <div class="overlay-info-card__subtitle">{safe_subtitle}</div>
    </div>
    <button class="overlay-info-card__close" data-info-card-close aria-label="Close reminders list">&times;</button>
  </div>
  <div class="overlay-info-card__body">
    {body}
  </div>
</div>
""".strip()


def _calendar_lookahead_hours(card: dict[str, Any]) -> int:
    """Return the look-ahead window (hours) for the calendar info card."""

    value = card.get("lookahead_hours")
    try:
        hours = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        hours = DEFAULT_CALENDAR_LOOKAHEAD_HOURS
    if hours <= 0:
        return DEFAULT_CALENDAR_LOOKAHEAD_HOURS
    return hours


def _build_update_info_overlay(snapshot: OverlaySnapshot, card: dict[str, Any]) -> str:
    """Build update progress overlay with animated spinner."""
    title = str(card.get("title") or "Updating Pulse").strip() or "Updating Pulse"
    text = str(card.get("text") or "Updating PulseOS...").strip()
    safe_title = html_escape(title)
    safe_text = html_escape(text)
    return f"""
<div class="overlay-card overlay-info-card overlay-info-card--update">
  <div class="overlay-info-card__header">
    <div class="overlay-info-card__title">{safe_title}</div>
  </div>
  <div class="overlay-info-card__text">
    <div class="overlay-update-spinner" aria-hidden="true"></div>
    <div>{safe_text}</div>
  </div>
</div>
""".strip()


# The project's first published year. The card renders this through the current year, so
# the notice stops going stale every January the way the hardcoded "2025" did.
COPYRIGHT_START_YEAR = 2025

# Curated subset shown on the config card — deliberately not every dependency, which
# wouldn't fit. Names must stay in step with pyproject's runtime dependencies: a dropped or
# renamed package renders here as a bare name with no version, silently, which is why
# tests/test_overlay.py asserts each one is still declared.
KEY_LIBRARIES = ("astral", "httpx", "icalendar", "paho-mqtt", "websockets", "wyoming")


def _copyright_years(now: datetime | None = None) -> str:
    current = (now or datetime.now()).year
    if current <= COPYRIGHT_START_YEAR:
        return str(COPYRIGHT_START_YEAR)
    return f"{COPYRIGHT_START_YEAR}-{current}"


def _get_library_versions() -> str:
    """Get versions of key libraries, formatted for display."""
    versions = []
    libraries = KEY_LIBRARIES
    for lib in libraries:
        try:
            ver = get_package_version(lib)
            safe_lib = html_escape(lib)
            safe_ver = html_escape(ver)
            versions.append(f"{safe_lib} {safe_ver}")
        except PackageNotFoundError:
            versions.append(html_escape(lib))
    # Split into two lines for better readability
    if len(versions) >= 3:
        line1 = " &bull; ".join(versions[:3])
        line2 = " &bull; ".join(versions[3:])
        return f"{line1}<br/>{line2}"
    return " &bull; ".join(versions)


def _build_help_info_overlay() -> str:
    sections = [
        (
            "Ask Me Anything",
            "Ask any question after the wake word and the LLM will answer.",
            [
                "What year was the Eiffel Tower built?",
                "Give me a recipe for banana bread",
                "Tell me a joke",
            ],
        ),
        (
            "Alarms",
            "Set, update, or remove alarms by voice.",
            [
                "Set an alarm for 7:30 AM",
                "Set an alarm for 8 AM every weekday",
                "Cancel my alarm / Delete the 8 AM alarm",
                "When is my next alarm?",
                "Show me my alarms",
            ],
        ),
        (
            "Timers",
            "Start, extend, or cancel countdown timers.",
            [
                "Set a 5 minute timer",
                "Set a 9 minute timer for pasta",
                "Add 3 minutes to the timer",
                "Cancel my timer / Cancel all timers",
                "Stop the timer",
            ],
        ),
        (
            "Reminders",
            "Create one-time or repeating reminders.",
            [
                "Remind me Monday at 8 AM to take out the trash",
                "Remind me every Monday morning to water the plants",
                "Remind me every 6 months to replace the HVAC filters",
                "Show me my reminders",
            ],
        ),
        (
            "Calendar",
            "View upcoming events from your synced calendars.",
            [
                "Show me my calendar",
                "What's my schedule?",
            ],
        ),
        (
            "Weather, News & Sports",
            "Get real-time info when configured.",
            [
                "What's the weather tomorrow?",
                "Will it rain today?",
                "What's the news?",
                "What are the NFL standings?",
                "When do the Penguins play next?",
            ],
        ),
        (
            "Music Controls",
            "Control your media player via Home Assistant.",
            [
                "Pause the music / Stop the music",
                "Next song / Skip song",
                "What song is this? / Who is this?",
            ],
        ),
        (
            "Smart Home",
            "Control lights, switches, fans, and scenes via Home Assistant.",
            [
                "Turn on the living room lights",
                "Dim the bedroom to 50 percent",
                "Set the kitchen lights to warm white",
                "Turn off the hallway fan",
                "Activate the movie scene",
            ],
        ),
        (
            "On-Screen Controls",
            "Tap the notification pills at the top of the display.",
            [
                "Config \u2014 sound picker, volume, brightness",
                "Alarm / Timer / Reminder \u2014 view, pause, delete",
                "Calendar \u2014 view upcoming events",
                "Earmuffs \u2014 mute / unmute the wake word",
            ],
        ),
    ]
    rows: list[str] = []
    for title, desc, examples in sections:
        safe_title = html_escape(title)
        safe_desc = html_escape(desc)
        example_items = "".join(f"<li>{html_escape(ex)}</li>" for ex in examples)
        rows.append(
            f'<div class="overlay-help-section">'
            f'<div class="overlay-help-section__title">{safe_title}</div>'
            f'<div class="overlay-help-section__desc">{safe_desc}</div>'
            f'<ul class="overlay-help-section__examples">{example_items}</ul>'
            f"</div>"
        )
    body = "".join(rows)
    return f"""
<div class="overlay-card overlay-info-card overlay-info-card--help">
  <div class="overlay-info-card__header">
    <div>
      <div class="overlay-info-card__title">What Can I Do?</div>
      <div class="overlay-info-card__subtitle">Say the wake word, then try any of these</div>
    </div>
    <button class="overlay-info-card__close" data-info-card-close aria-label="Close help">&times;</button>
  </div>
  <div class="overlay-info-card__body">
    {body}
  </div>
</div>
""".strip()


def _build_config_info_overlay() -> str:
    library_versions = _get_library_versions()
    copyright_years = _copyright_years()
    safe_version = html_escape(__version__)
    return f"""
<div class="overlay-card overlay-info-card overlay-info-card--config">
  <div class="overlay-info-card__header">
    <div class="overlay-info-card__title">Config</div>
    <button class="overlay-info-card__close" data-info-card-close aria-label="Close config">&times;</button>
  </div>
  <div class="overlay-info-card__body">
    <div class="overlay-config-logo">
      <div class="overlay-config-logo__mark" role="img" aria-label="Graystorm Pulse">
        <span class="overlay-config-logo__gray">Graystorm</span><span class="overlay-config-logo__pulse">Pulse</span>
      </div>
    </div>
    <div class="overlay-card__actions">
      <button class="overlay-button" data-config-action="show_sounds">
        <span aria-hidden="true">🔊</span> Sound picker
      </button>
      <button class="overlay-button overlay-button--ghost" data-config-action="show_device_controls">
        <span aria-hidden="true">⚙️</span> Device controls
      </button>
    </div>
    <div class="overlay-config-about">
      <div class="overlay-config-about__title">About</div>
      <div class="overlay-config-about__section">
        <div class="overlay-config-about__label">Version</div>
        <div class="overlay-config-about__value">{safe_version}</div>
      </div>
      <div class="overlay-config-about__section">
        <div class="overlay-config-about__label">License</div>
        <div class="overlay-config-about__value">MIT License &copy; {copyright_years} Jeffrey Culverhouse</div>
      </div>
      <div class="overlay-config-about__section">
        <div class="overlay-config-about__label">Key Libraries</div>
        <div class="overlay-config-about__value">
          {library_versions}
        </div>
      </div>
    </div>
  </div>
</div>
""".strip()


# Font names come from fontconfig on the device, so they are not trusted input for a style
# attribute. Anything carrying CSS punctuation is rendered without a preview rather than
# escaped and hoped for — the preview is a nicety, breaking out of the attribute is not.
_UNSAFE_FONT_CHARS = set("\"';{}\\<>()")


def _css_font_style(name: str) -> str:
    """A style attribute previewing this font, or "" when the name can't be shown safely."""
    cleaned = name.strip()
    # "System default" is a sentinel, not a font, so it has nothing to preview.
    if not cleaned or cleaned == OVERLAY_FONT_DEFAULT_OPTION or _UNSAFE_FONT_CHARS & set(cleaned):
        return ""
    return f" style=\"font-family: '{html_escape(cleaned, quote=True)}', sans-serif\""


def _build_device_controls_info_overlay(card: dict[str, Any]) -> str:
    brightness_supported = bool(card.get("brightness_supported"))
    volume_supported = bool(card.get("volume_supported", True))
    brightness_value = _coerce_percent(card.get("brightness"))
    volume_value = _coerce_percent(card.get("volume"))

    def _render_control(
        *,
        kind: str,
        label: str,
        description: str,
        supported: bool,
        value: int | None,
        step: int = 5,
    ) -> str:
        slider_value = value if value is not None else 50
        disabled_attr = " disabled" if not supported else ""
        value_label = f"{slider_value}%" if value is not None else ("Not available" if not supported else "—")
        note = '<div class="overlay-control__note">Not available on this device.</div>' if not supported else ""
        escaped_label = html_escape(label)
        escaped_description = html_escape(description)
        return f"""
  <div class="overlay-control">
    <div class="overlay-control__header">
      <div>
        <div class="overlay-control__label">{escaped_label}</div>
        <div class="overlay-control__description">{escaped_description}</div>
      </div>
      <div class="overlay-control__value" data-control-value="{kind}">{value_label}</div>
    </div>
    <div class="overlay-control__inputs">
      <button
        class="overlay-icon-button"
        data-step-control="{kind}"
        data-step="-{step}"
        aria-label="{escaped_label} minus {step}%"
        {disabled_attr}
      >-</button>
      <input
        class="overlay-control__slider"
        type="range"
        min="0"
        max="100"
        step="1"
        value="{slider_value}"
        data-control-slider="{kind}"
        aria-label="{escaped_label} slider"
        {disabled_attr}
      />
      <button
        class="overlay-icon-button"
        data-step-control="{kind}"
        data-step="{step}"
        aria-label="{escaped_label} plus {step}%"
        {disabled_attr}
      >+</button>
    </div>
    {note}
  </div>
            """.strip()

    brightness_markup = _render_control(
        kind="brightness",
        label="Brightness",
        description="Adjust the screen backlight.",
        supported=brightness_supported,
        value=brightness_value,
    )
    volume_markup = _render_control(
        kind="volume",
        label="Volume",
        description="Adjust speaker volume.",
        supported=volume_supported,
        value=volume_value,
        step=5,
    )

    # The day/night targets are what the sunrise/sunset automation drives toward, as
    # opposed to the live backlight above them, so they sit together under brightness.
    targets_markup = ""
    day_value = _coerce_percent(card.get("day_brightness"))
    night_value = _coerce_percent(card.get("night_brightness"))
    if brightness_supported and (day_value is not None or night_value is not None):
        targets_markup = (
            '<div class="overlay-control-group">'
            '<div class="overlay-control-group__title">Automatic brightness targets</div>'
            + _render_control(
                kind="day_brightness",
                label="Day target",
                description="Backlight level the sunrise schedule aims for.",
                supported=True,
                value=day_value,
            )
            + _render_control(
                kind="night_brightness",
                label="Night target",
                description="Backlight level the sunset schedule aims for.",
                supported=True,
                value=night_value,
            )
            + "</div>"
        )

    def _render_option_picker(
        *,
        entries: Any,
        current: Any,
        attribute: str,
        label: str,
        description: str,
        size: int = 6,
    ) -> str:
        """A plain listbox. Same shape as the font picker, without the face previews.

        Rendered inline (size=N) rather than as a dropdown for the same reason the font
        list is: a native popup opens against the top edge and covers a 720px kiosk.
        """
        if not isinstance(entries, list) or not entries:
            return ""
        current_value = str(current or entries[0])
        options = "".join(
            f'<option value="{html_escape(str(name), quote=True)}"'
            f"{' selected' if str(name) == current_value else ''}>{html_escape(str(name))}</option>"
            for name in entries
        )
        return f"""
  <div class="overlay-control">
    <div class="overlay-control__header">
      <div>
        <div class="overlay-control__label">{html_escape(label)}</div>
        <div class="overlay-control__description">{html_escape(description)}</div>
      </div>
    </div>
    <select class="overlay-control__select" {attribute} size="{size}"
            aria-label="{html_escape(label, quote=True)}">
      {options}
    </select>
  </div>
""".strip()

    def _render_font_picker(*, entries: Any, current: Any, attribute: str, label: str, description: str) -> str:
        if not isinstance(entries, list) or not entries:
            return ""
        current_font = str(current or entries[0])
        options = "".join(
            f'<option value="{html_escape(str(name), quote=True)}"{_css_font_style(str(name))}'
            f"{' selected' if str(name) == current_font else ''}>{html_escape(str(name))}</option>"
            for name in entries
        )
        return f"""
  <div class="overlay-control">
    <div class="overlay-control__header">
      <div>
        <div class="overlay-control__label">{html_escape(label)}</div>
        <div class="overlay-control__description">{html_escape(description)}</div>
      </div>
    </div>
    <select class="overlay-control__select" {attribute} size="6"
            aria-label="{html_escape(label, quote=True)}"{_css_font_style(current_font)}>
      {options}
    </select>
  </div>
""".strip()

    theme_markup = _render_option_picker(
        entries=card.get("themes"),
        current=card.get("theme"),
        attribute="data-theme-select",
        label="Theme",
        description="Colours, shapes, and the typeface behind \u201cTheme default\u201d.",
    )

    # Two pickers, because the clock is the one element rendered at 100px+ and a face
    # chosen to stay legible in a 14px badge often looks wrong that large.
    font_markup = _render_font_picker(
        entries=card.get("fonts"),
        current=card.get("font"),
        attribute="data-font-select",
        label="Overlay font",
        description="Typeface for everything except the clock.",
    )
    clock_font_markup = _render_font_picker(
        entries=card.get("clock_fonts"),
        current=card.get("clock_font"),
        attribute="data-clock-font-select",
        label="Clock font",
        description="Typeface for the big clock.",
    )

    actions: list[str] = []
    if card.get("home_supported"):
        actions.append(
            '<button class="overlay-button overlay-button--ghost" data-config-action="go_home">'
            '<span aria-hidden="true">\U0001f3e0</span> Go home</button>'
        )
    if card.get("reboot_supported"):
        # Two taps on purpose: this card is a touchscreen on a wall, and a single stray
        # press should never be able to restart the room. The JS arms it, then fires.
        actions.append(
            '<button class="overlay-button overlay-button--danger" data-reboot-button '
            'data-confirm-label="Tap again to reboot">'
            '<span aria-hidden="true">\u21bb</span> Reboot</button>'
        )
    actions_markup = f'<div class="overlay-device-actions">{"".join(actions)}</div>' if actions else ""

    return f"""
<div class="overlay-card overlay-info-card overlay-info-card--device">
  <div class="overlay-info-card__header">
    <div>
      <div class="overlay-info-card__title">Device controls</div>
      <div class="overlay-info-card__subtitle">Brightness, volume, theme, font, and power.</div>
    </div>
    <button class="overlay-info-card__close" data-info-card-close aria-label="Close device controls">&times;</button>
  </div>
  <div class="overlay-info-card__body overlay-device-controls">
    {brightness_markup}
    {targets_markup}
    {volume_markup}
    {theme_markup}
    {font_markup}
    {clock_font_markup}
    {actions_markup}
  </div>
</div>
""".strip()


def _build_sounds_info_overlay(card: dict[str, Any]) -> str:
    sounds = card.get("sounds") or []
    entries: list[str] = []
    for entry in sounds:
        if not isinstance(entry, dict):
            continue
        sound_id = str(entry.get("id") or "").strip()
        if not sound_id:
            continue
        label = str(entry.get("label") or sound_id).strip() or sound_id
        kinds = tuple(kind for kind in entry.get("kinds") or () if isinstance(kind, str)) or ("alarm",)
        built_in = bool(entry.get("built_in"))
        is_default: dict[str, bool] = entry.get("is_default") or {}
        kind_badge = ", ".join(kind.title() for kind in kinds)
        source_badge = "Built-in" if built_in else "Custom"
        default_labels = [
            f"Default {kind}"
            for kind, is_def in is_default.items()
            if is_def and kind in {"alarm", "timer", "reminder", "notification"}
        ]
        default_label = " · ".join(default_labels)
        meta_parts = [kind_badge, source_badge]
        if default_label:
            meta_parts.append(default_label)
        meta = " · ".join(meta_parts)
        primary_kind = kinds[0]
        safe_id = html_escape(sound_id, quote=True)
        entries.append(
            f"""
  <div class="overlay-sound-row">
    <div class="overlay-sound-row__body">
      <div class="overlay-sound-row__label">{html_escape(label)}</div>
      <div class="overlay-sound-row__meta">{html_escape(meta)}</div>
    </div>
    <div class="overlay-sound-row__actions">
      <button
        class="overlay-button overlay-button--small"
        data-play-sound="once"
        data-sound-id="{safe_id}"
        data-sound-kind="{primary_kind}"
      >Listen</button>
      <button
        class="overlay-button overlay-button--small overlay-button--ghost"
        data-play-sound="repeat"
        data-sound-id="{safe_id}"
        data-sound-kind="{primary_kind}"
      >Alarm loop</button>
    </div>
  </div>
            """.strip()
        )
    if not entries:
        body = '<div class="overlay-info-card__empty">No sounds found.</div>'
    else:
        body = '<div class="overlay-sound-list">' + "".join(entries) + "</div>"
    return f"""
<div class="overlay-card overlay-info-card overlay-info-card--sounds">
  <div class="overlay-info-card__header">
    <div>
      <div class="overlay-info-card__title">Sound picker</div>
      <div class="overlay-info-card__subtitle">Tap to preview once or as an alarm loop.</div>
    </div>
    <button class="overlay-info-card__close" data-info-card-close aria-label="Close sound picker">&times;</button>
  </div>
  <div class="overlay-info-card__body">
    {body}
  </div>
</div>
""".strip()


def _build_calendar_info_overlay(snapshot: OverlaySnapshot, card: dict[str, Any]) -> str:
    payload_events = card.get("events")
    if isinstance(payload_events, list) and payload_events:
        events: Iterable[dict[str, Any]] = tuple(item for item in payload_events if isinstance(item, dict))
    else:
        events = snapshot.calendar_events or ()
    entries = _format_calendar_event_entries(events)
    title = str(card.get("title") or "Calendar").strip() or "Calendar"
    lookahead_hours = _calendar_lookahead_hours(card)
    subtitle = card.get("text") or f"Upcoming events in the next {lookahead_hours} hours."
    safe_title = html_escape(title)
    safe_subtitle = html_escape(subtitle)
    if not entries:
        body = '<div class="overlay-info-card__empty">No upcoming calendar events.</div>'
    else:
        body_rows = []
        current_date = None
        for entry in entries:
            entry_date = entry.get("date_only")
            if entry_date and entry_date != current_date:
                if current_date is not None:
                    body_rows.append('<div class="overlay-info-card__date-divider"></div>')
                current_date = entry_date
            row_class = "overlay-info-card__reminder"
            if entry.get("declined"):
                row_class += " overlay-info-card__reminder--declined"
            label = html_escape(entry["label"])
            meta = html_escape(entry["meta"])
            subtext = entry.get("subtext")
            subtext_html = ""
            if subtext:
                subtext_html = f'<div class="overlay-info-card__reminder-meta">{html_escape(subtext)}</div>'
            month_abbr = html_escape(entry.get("month_abbr", ""))
            day_num = html_escape(entry.get("day_num", ""))
            month = entry.get("month", 1)
            month_color = _get_month_color(month)
            icon_html = f"""
    <div class="overlay-info-card__calendar-icon" style="background: {month_color};">
      <div class="overlay-info-card__calendar-icon-month">{month_abbr}</div>
      <div class="overlay-info-card__calendar-icon-day">{day_num}</div>
    </div>
            """.strip()
            body_rows.append(
                f"""
  <div class="{row_class}">
    {icon_html}
    <div class="overlay-info-card__reminder-body">
      <div class="overlay-info-card__reminder-label">{label}</div>
      <div class="overlay-info-card__reminder-meta">{meta}</div>
      {subtext_html}
    </div>
  </div>
                """.strip()
            )
        body = '<div class="overlay-info-card__alarm-list">' + "".join(body_rows) + "</div>"
    return f"""
<div class="overlay-card overlay-info-card overlay-info-card--alarms">
  <div class="overlay-info-card__header">
    <div>
      <div class="overlay-info-card__title">{safe_title}</div>
      <div class="overlay-info-card__subtitle">{safe_subtitle}</div>
    </div>
    <button class="overlay-info-card__close" data-info-card-close aria-label="Close calendar list">&times;</button>
  </div>
  <div class="overlay-info-card__body">
    {body}
  </div>
</div>
""".strip()


def _build_weather_info_overlay(snapshot: OverlaySnapshot, card: dict[str, Any]) -> str:
    units = str(card.get("units") or "").strip()
    raw_days = card.get("days")
    entries = [entry for entry in raw_days if isinstance(entry, dict)] if isinstance(raw_days, list) else []
    title = str(card.get("title") or "Weather").strip() or "Weather"
    subtitle = str(card.get("subtitle") or card.get("text") or "").strip()
    safe_title = html_escape(title)
    subtitle_html = f'<div class="overlay-info-card__subtitle">{html_escape(subtitle)}</div>' if subtitle else ""
    if not entries:
        body = '<div class="overlay-info-card__empty">No forecast available.</div>'
    else:
        rows = []
        current_entry = card.get("current") if isinstance(card.get("current"), dict) else None
        current_html = ""
        if current_entry:
            current_icon = _weather_icon_uri(str(current_entry.get("icon") or ""))
            if current_icon:
                current_icon_html = f'<img src="{current_icon}" alt="Current conditions icon" loading="lazy" />'
            else:
                current_icon_html = '<div class="overlay-weather-row__icon-placeholder" aria-hidden="true">☁️</div>'
            current_meta = (
                f"{html_escape(current_entry.get('temp') or '—')}{html_escape(current_entry.get('units') or '')}"
            )
            current_desc = current_entry.get("description")
            if current_desc:
                current_meta = f"{current_meta} · {html_escape(str(current_desc))}"
            current_label = html_escape(str(current_entry.get("label") or "Now"))
            current_html = (
                '<div class="overlay-weather__current">'
                '<div class="overlay-weather-row">'
                f'<div class="overlay-weather-row__icon">{current_icon_html}</div>'
                '<div class="overlay-weather-row__details">'
                f'<div class="overlay-weather-row__label">{current_label}</div>'
                f'<div class="overlay-weather-row__meta">{current_meta}</div>'
                "</div></div></div>"
                '<div class="overlay-weather__divider"></div>'
            )
        for entry in entries:
            label = html_escape(str(entry.get("label") or "—"))
            high = entry.get("high")
            low = entry.get("low")
            precip = entry.get("precip")
            icon_key = str(entry.get("icon") or "")
            icon_uri = _weather_icon_uri(icon_key)
            if icon_uri:
                icon_html = f'<img src="{icon_uri}" alt="{html_escape(icon_key)} icon" loading="lazy" />'
            else:
                icon_html = '<div class="overlay-weather-row__icon-placeholder" aria-hidden="true">☁️</div>'
            meta_parts = []
            if high:
                meta_parts.append(f"High {html_escape(str(high))}{html_escape(units)}")
            if low:
                meta_parts.append(f"Low {html_escape(str(low))}{html_escape(units)}")
            if precip is not None:
                meta_parts.append(f"Precip {int(precip)}%")
            meta_text = " · ".join(meta_parts)
            rows.append(
                f"""
  <div class="overlay-weather-row">
    <div class="overlay-weather-row__icon">{icon_html}</div>
    <div class="overlay-weather-row__details">
      <div class="overlay-weather-row__label">{label}</div>
      <div class="overlay-weather-row__meta">{meta_text}</div>
    </div>
  </div>
                """.strip()
            )
        body = '<div class="overlay-weather">' + current_html + "".join(rows) + "</div>"
    return f"""
<div class="overlay-card overlay-info-card overlay-info-card--weather">
  <div class="overlay-info-card__header">
    <div>
      <div class="overlay-info-card__title">{safe_title}</div>
      {subtitle_html}
    </div>
    <button class="overlay-info-card__close" data-info-card-close aria-label="Close weather list">&times;</button>
  </div>
  <div class="overlay-info-card__body">
    {body}
  </div>
</div>
""".strip()


def _nws_paragraphs(text: str) -> list[str]:
    """Split NWS bulletin text into paragraphs, undoing its fixed-width hard wrapping.

    NWS ships plain text hard-wrapped at roughly 68 columns, with blank lines between
    paragraphs. Rendering it verbatim gives ragged 68-char lines on a 1280px display, so
    single newlines are joined back into flowing text and only blank lines break.
    """
    paragraphs: list[str] = []
    for block in (text or "").split("\n\n"):
        joined = " ".join(part.strip() for part in block.split("\n") if part.strip())
        if joined:
            paragraphs.append(joined)
    return paragraphs


def _build_weather_alerts_info_overlay(
    snapshot: OverlaySnapshot,
    card: dict[str, Any],
    *,
    hour12: bool = True,
) -> str:
    """Full detail for ONE alert, with prev/next when several are active.

    Deliberately not a stacked list: a coastal point can sit under half a dozen products
    at once, and eight NWS bulletins in one card is a scroll nobody reads. The banner is
    already showing one alert at a time, so tapping it opens that one — the index rides
    along on the click (see data-alert-index) rather than always landing on the most
    urgent one.

    Reads the alerts off the snapshot rather than off the card payload, so a card left
    open through a poll picks up new alerts and drops expired ones instead of freezing
    whatever was active at the moment somebody tapped.
    """
    alerts = [item for item in (snapshot.weather_alerts or ()) if isinstance(item, dict)]
    if not alerts:
        body = '<div class="overlay-info-card__empty">No active weather alerts.</div>'
        subtitle_html = ""
        nav_html = ""
    else:
        try:
            index = int(card.get("index") or 0)
        except (TypeError, ValueError):
            index = 0
        # Clamped, not wrapped: alerts expire while a card is open, and an index pointing
        # past the end should land on the last one rather than silently jump to the first.
        index = max(0, min(index, len(alerts) - 1))
        alert = alerts[index]
        total = len(alerts)

        tier = str(alert.get("tier") or "statement").strip().lower()
        if tier not in TIER_RANK:
            tier = "statement"
        until = _format_alert_until(alert, hour12=hour12)
        meta_parts = [part for part in (str(alert.get("sender") or "").strip(), until) if part]
        meta_html = (
            f'<div class="overlay-alert__meta">{html_escape(" · ".join(meta_parts))}</div>' if meta_parts else ""
        )
        area = str(alert.get("area") or "").strip()
        area_html = f'<div class="overlay-alert__area">{html_escape(area)}</div>' if area else ""
        description_html = "".join(
            f"<p>{html_escape(paragraph)}</p>" for paragraph in _nws_paragraphs(str(alert.get("description") or ""))
        )
        instruction_paragraphs = _nws_paragraphs(str(alert.get("instruction") or ""))
        instruction_html = (
            '<div class="overlay-alert__instruction">'
            + "".join(f"<p>{html_escape(paragraph)}</p>" for paragraph in instruction_paragraphs)
            + "</div>"
            if instruction_paragraphs
            else ""
        )
        body = (
            f'<div class="overlay-alert overlay-alert--{tier}">'
            f'<div class="overlay-alert__event">{html_escape(_weather_alert_label(alert))}</div>'
            f"{meta_html}{area_html}"
            f'<div class="overlay-alert__body">{description_html}</div>'
            f"{instruction_html}"
            "</div>"
        )
        subtitle = f"{index + 1} of {total}" if total > 1 else ""
        subtitle_html = f'<div class="overlay-info-card__subtitle">{html_escape(subtitle)}</div>' if subtitle else ""
        nav_html = _build_weather_alert_nav(index, total) if total > 1 else ""
    return f"""
<div class="overlay-card overlay-info-card overlay-info-card--weather-alerts">
  <div class="overlay-info-card__header">
    <div>
      <div class="overlay-info-card__title">Weather Alerts</div>
      {subtitle_html}
    </div>
    <button class="overlay-info-card__close" data-info-card-close aria-label="Close weather alerts">&times;</button>
  </div>
  <div class="overlay-info-card__body">
    {body}
  </div>
  {nav_html}
</div>
""".strip()


def _build_weather_alert_nav(index: int, total: int) -> str:
    """Prev/next for the alert card.

    Wraps rather than disabling at the ends: stepping off a short ring and finding a dead
    button reads as broken, and with two alerts either button should just show the other.
    """
    previous_index = (index - 1) % total
    next_index = (index + 1) % total
    return (
        '<div class="overlay-alert-nav">'
        '<span class="overlay-alert-nav__button" role="button" tabindex="0" '
        f'data-badge-action="show_weather_alerts" data-alert-index="{previous_index}" '
        'aria-label="Previous alert">&#8249; Prev</span>'
        '<span class="overlay-alert-nav__button" role="button" tabindex="0" '
        f'data-badge-action="show_weather_alerts" data-alert-index="{next_index}" '
        'aria-label="Next alert">Next &#8250;</span>'
        "</div>"
    )


def _build_lights_info_overlay(card: dict[str, Any]) -> str:
    entries = card.get("lights")
    title = str(card.get("title") or "Lights").strip() or "Lights"
    subtitle = str(card.get("subtitle") or "").strip()
    safe_title = html_escape(title)
    subtitle_html = f'<div class="overlay-info-card__subtitle">{html_escape(subtitle)}</div>' if subtitle else ""
    if not isinstance(entries, list) or not entries:
        body = '<div class="overlay-info-card__empty">No lights to show.</div>'
    else:
        rows: list[str] = []
        for light in entries:
            if not isinstance(light, dict):
                continue
            name = html_escape(str(light.get("name") or light.get("entity_id") or "Light"))
            state = str(light.get("state") or "unknown").title()
            brightness = light.get("brightness_pct")
            color_temp = light.get("color_temp")
            area = str(light.get("area") or "").strip()
            meta_parts = [state]
            if isinstance(brightness, int | float):
                meta_parts.append(f"{int(brightness)}%")
            if color_temp:
                meta_parts.append(str(color_temp))
            if area:
                meta_parts.append(area)
            meta = " · ".join(meta_parts)
            rows.append(
                f"""
  <div class="overlay-info-card__reminder">
    <div class="overlay-info-card__reminder-body">
      <div class="overlay-info-card__reminder-label">{name}</div>
      <div class="overlay-info-card__reminder-meta">{html_escape(meta)}</div>
    </div>
  </div>
                """.strip()
            )
        body = '<div class="overlay-info-card__alarm-list">' + "".join(rows) + "</div>"
    return f"""
<div class="overlay-card overlay-info-card overlay-info-card--lights">
  <div class="overlay-info-card__header">
    <div>
      <div class="overlay-info-card__title">{safe_title}</div>
      {subtitle_html}
    </div>
    <button class="overlay-info-card__close" data-info-card-close aria-label="Close lights list">&times;</button>
  </div>
  <div class="overlay-info-card__body">
    {body}
  </div>
</div>
""".strip()


def _build_routines_info_overlay(card: dict[str, Any]) -> str:
    routines = card.get("routines")
    title = str(card.get("title") or "Routines").strip() or "Routines"
    subtitle = str(card.get("subtitle") or "").strip()
    safe_title = html_escape(title)
    subtitle_html = f'<div class="overlay-info-card__subtitle">{html_escape(subtitle)}</div>' if subtitle else ""
    if not isinstance(routines, list) or not routines:
        body = '<div class="overlay-info-card__empty">No routines available.</div>'
    else:
        rows: list[str] = []
        for routine in routines:
            if not isinstance(routine, dict):
                continue
            label = html_escape(str(routine.get("label") or routine.get("slug") or "Routine"))
            desc = html_escape(str(routine.get("description") or ""))
            rows.append(
                f"""
  <div class="overlay-info-card__reminder">
    <div class="overlay-info-card__reminder-body">
      <div class="overlay-info-card__reminder-label">{label}</div>
      <div class="overlay-info-card__reminder-meta">{desc}</div>
    </div>
  </div>
                """.strip()
            )
        body = '<div class="overlay-info-card__alarm-list">' + "".join(rows) + "</div>"
    return f"""
<div class="overlay-card overlay-info-card overlay-info-card--routines">
  <div class="overlay-info-card__header">
    <div>
      <div class="overlay-info-card__title">{safe_title}</div>
      {subtitle_html}
    </div>
    <button class="overlay-info-card__close" data-info-card-close aria-label="Close routines list">&times;</button>
  </div>
  <div class="overlay-info-card__body">
    {body}
  </div>
</div>
""".strip()


def _build_health_info_overlay(card: dict[str, Any]) -> str:
    items = card.get("items")
    title = str(card.get("title") or "Health").strip() or "Health"
    subtitle = str(card.get("subtitle") or "").strip()
    safe_title = html_escape(title)
    subtitle_html = f'<div class="overlay-info-card__subtitle">{html_escape(subtitle)}</div>' if subtitle else ""
    if not isinstance(items, list) or not items:
        body = '<div class="overlay-info-card__empty">No health details.</div>'
    else:
        rows: list[str] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            label = html_escape(str(item.get("label") or "Status"))
            value = html_escape(str(item.get("value") or ""))
            rows.append(
                f"""
  <div class="overlay-info-card__reminder">
    <div class="overlay-info-card__reminder-body">
      <div class="overlay-info-card__reminder-label">{label}</div>
      <div class="overlay-info-card__reminder-meta">{value}</div>
    </div>
  </div>
                """.strip()
            )
        body = '<div class="overlay-info-card__alarm-list">' + "".join(rows) + "</div>"
    return f"""
<div class="overlay-card overlay-info-card overlay-info-card--health">
  <div class="overlay-info-card__header">
    <div>
      <div class="overlay-info-card__title">{safe_title}</div>
      {subtitle_html}
    </div>
    <button class="overlay-info-card__close" data-info-card-close aria-label="Close health status">&times;</button>
  </div>
  <div class="overlay-info-card__body">
    {body}
  </div>
</div>
""".strip()


def _build_network_info_overlay(snapshot: OverlaySnapshot) -> str:
    """Detail card behind the connectivity pill.

    Reads the live snapshot rather than a payload frozen at tap time, so an open card
    tracks the poll — which is what makes it usable for watching a link actually
    recover instead of having to close and reopen it.

    The AP address earns its place here despite being the least human-readable line on
    the card: this fleet pins kiosks to specific access points, an AP outage silently
    strips that pin, and "which radio am I actually on" is then the only question that
    distinguishes a healthy roam from a stalled one. It is also precisely the thing you
    cannot go look up over SSH when the answer is bad.
    """
    network = snapshot.network
    if not network:
        # No reading has happened yet (or the pill is turned off). That is emphatically
        # not the same as "this device has no wireless adapter", and saying so would
        # send somebody looking for a hardware fault that doesn't exist.
        return _network_info_shell('<div class="overlay-info-card__empty">Network status is not available yet.</div>')
    rows: list[tuple[str, str]] = []

    wifi_interface = str(network.get("wifi_interface") or "")
    if not network.get("wifi_present"):
        rows.append(("WiFi", "No wireless adapter"))
    elif not network.get("wifi_up"):
        rows.append(("WiFi", f"Disconnected ({wifi_interface})" if wifi_interface else "Disconnected"))
    else:
        bars = network.get("bars")
        dbm = network.get("dbm")
        if isinstance(bars, int) and isinstance(dbm, int):
            quality = {4: "excellent", 3: "good", 2: "fair", 1: "weak"}.get(bars, "unusable")
            rows.append(("Signal", f"{bars}/4 — {quality} ({dbm} dBm)"))
        elif isinstance(dbm, int):
            rows.append(("Signal", f"{dbm} dBm"))
        else:
            rows.append(("Signal", "Connected, strength unknown"))
        rows.append(("Network", str(network.get("ssid") or "").strip() or "Unknown"))
        bssid = str(network.get("bssid") or "").strip()
        if bssid:
            rows.append(("Access point", bssid))
        rows.append(("IP address", str(network.get("wifi_ip") or "").strip() or "None — DHCP has not completed"))
        if wifi_interface:
            rows.append(("Interface", wifi_interface))

    ethernet = str(network.get("ethernet") or "none")
    ethernet_interface = str(network.get("ethernet_interface") or "")
    if ethernet == "up":
        address = str(network.get("ethernet_ip") or "").strip()
        rows.append(("Ethernet", f"Connected — {address}" if address else "Connected"))
    elif ethernet == "down":
        rows.append(("Ethernet", "Cable connected but no IP address — DHCP has not completed"))
    elif ethernet == "absent":
        rows.append(
            ("Ethernet", f"No cable connected ({ethernet_interface})" if ethernet_interface else "No cable connected")
        )

    entries = "".join(
        f"""
  <div class="overlay-info-card__reminder">
    <div class="overlay-info-card__reminder-body">
      <div class="overlay-info-card__reminder-label">{html_escape(label)}</div>
      <div class="overlay-info-card__reminder-meta">{html_escape(value)}</div>
    </div>
  </div>
            """.strip()
        for label, value in rows
    )
    return _network_info_shell('<div class="overlay-info-card__alarm-list">' + entries + "</div>")


def _network_info_shell(body: str) -> str:
    return f"""
<div class="overlay-card overlay-info-card overlay-info-card--network">
  <div class="overlay-info-card__header">
    <div>
      <div class="overlay-info-card__title">Network</div>
    </div>
    <button class="overlay-info-card__close" data-info-card-close aria-label="Close network status">&times;</button>
  </div>
  <div class="overlay-info-card__body">
    {body}
  </div>
</div>
""".strip()


def _format_alarm_info_entries(alarms: Iterable[dict[str, Any]]) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    for alarm in alarms:
        if not isinstance(alarm, dict):
            continue
        event_id = alarm.get("id")
        if not event_id:
            continue
        label = str(alarm.get("label") or "Alarm")
        time_phrase = _format_alarm_time_phrase(alarm)
        days_phrase = _format_alarm_days_phrase(alarm)
        meta = f"{time_phrase} · {days_phrase}" if days_phrase else time_phrase
        status = str(alarm.get("status") or "").lower()
        entries.append({"id": str(event_id), "label": label, "meta": meta, "status": status})
    return entries


def _format_reminder_info_entries(reminders: Iterable[dict[str, Any]]) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    for reminder in reminders:
        if not isinstance(reminder, dict):
            continue
        event_id = reminder.get("id")
        if not event_id:
            continue
        label = str(reminder.get("label") or "Reminder")
        meta = _format_reminder_meta_text(reminder)
        entries.append({"id": str(event_id), "label": label, "meta": meta})
    return entries


def _get_month_color(month: int) -> str:
    """Return a color for the given month (1-12), rotating through 4 colors."""
    colors = [
        "rgba(52, 199, 89, 0.3)",  # Green
        "rgba(0, 122, 255, 0.3)",  # Blue
        "rgba(255, 149, 0, 0.3)",  # Orange
        "rgba(255, 45, 85, 0.3)",  # Red/Pink
    ]
    return colors[(month - 1) % len(colors)]


def _format_calendar_event_entries(events: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for event in events:
        if not isinstance(event, dict):
            continue
        label = str(event.get("summary") or "Calendar event")
        start_dt = _parse_datetime_value(event.get("start_local") or event.get("start"))
        if not start_dt:
            continue
        all_day = bool(event.get("all_day"))
        date_text = start_dt.strftime("%a, %b %-d")
        month_abbr = start_dt.strftime("%b")
        day_num = start_dt.strftime("%-d")
        if all_day:
            time_text = "All day"
        else:
            time_text = start_dt.strftime("%-I:%M %p")
        meta = f"{date_text} · {time_text}"
        calendar_name = event.get("calendar_name")
        if calendar_name:
            meta = f"{meta} — {calendar_name}"
        declined = bool(event.get("declined"))
        if declined:
            meta = f"{meta} · Declined"
        location = str(event.get("location") or "").strip()
        entry: dict[str, Any] = {
            "label": label,
            "meta": meta,
            "declined": declined,
            "date_only": start_dt.date(),
            "date_text": date_text,
            "month_abbr": month_abbr,
            "day_num": day_num,
            "month": start_dt.month,
        }
        if location:
            entry["subtext"] = location
        entries.append(entry)
    return entries


@lru_cache(maxsize=32)
def _load_weather_icon_data(icon_key: str) -> str | None:
    if not icon_key:
        return None
    path = WEATHER_ICON_DIR / f"{icon_key}.png"
    if not path.exists():
        return None
    try:
        encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    except OSError:
        return None
    return f"data:image/png;base64,{encoded}"


def _weather_icon_uri(icon_key: str) -> str | None:
    return _load_weather_icon_data(icon_key)


def _format_alarm_time_phrase(alarm: dict[str, Any], *, hour12: bool = True) -> str:
    fmt = "%-I:%M %p" if hour12 else "%H:%M"
    time_text = str(alarm.get("time_of_day") or alarm.get("time") or "").strip()
    if time_text:
        try:
            dt = datetime.strptime(time_text, "%H:%M").replace(year=1900, month=1, day=1)
            return dt.strftime(fmt)
        except ValueError:
            pass
    next_fire = _parse_timestamp(alarm.get("next_fire"))
    if next_fire:
        dt = datetime.fromtimestamp(next_fire)
        return dt.strftime(fmt)
    return "—"


def _format_alarm_days_phrase(alarm: dict[str, Any]) -> str:
    days = _normalize_repeat_day_indexes(alarm)
    if not days:
        return "One-time"
    normalized = sorted(set(days))
    if normalized == [0, 1, 2, 3, 4]:
        return "Weekdays"
    if normalized == [5, 6]:
        return "Weekends"
    if normalized == list(range(7)):
        return "Every day"
    names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    return ", ".join(names[idx % 7] for idx in normalized)


def _compute_next_n_alarm_fires(
    alarm: dict[str, Any],
    n: int,
) -> list[datetime]:
    """Compute the next N potential fire times for an alarm based on repeat_days only.

    This returns ALL potential fire times regardless of pause/skip state.
    Button state (will fire vs won't fire) is determined separately in the UI.

    Args:
        alarm: Alarm dict with 'time', 'repeat_days' keys
        n: Number of fire times to compute

    Returns:
        List of datetime objects representing next N potential fire times.
        May return fewer than N if alarm is very sparse.
    """
    time_str = alarm.get("time")
    if not time_str:
        return []

    repeat_days = _normalize_repeat_day_indexes(alarm)
    now = datetime.now().astimezone()

    # Parse time
    try:
        parts = time_str.split(":")
        hour = int(parts[0])
        minute = int(parts[1]) if len(parts) > 1 else 0
    except (ValueError, AttributeError, IndexError):
        return []

    fire_times: list[datetime] = []
    candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)

    # For one-time alarms
    if not repeat_days:
        if candidate <= now:
            candidate += timedelta(days=1)
        return [candidate]

    # For repeating alarms - show all potential fire times based on repeat_days
    day_set = set(d % 7 for d in repeat_days)
    search_limit = 90  # Search up to 90 days

    for offset in range(search_limit):
        attempt = candidate + timedelta(days=offset)
        if attempt <= now:
            continue
        if attempt.weekday() not in day_set:
            continue

        fire_times.append(attempt)
        if len(fire_times) >= n:
            break

    return fire_times


def _format_reminder_meta_text(reminder: dict[str, Any]) -> str:
    next_fire = _parse_timestamp(reminder.get("next_fire"))
    if next_fire:
        dt = datetime.fromtimestamp(next_fire)
        meta = dt.strftime("%b %-d · %-I:%M %p")
    else:
        meta = "—"
    metadata = reminder.get("metadata") or {}
    reminder_meta = metadata.get("reminder") if isinstance(metadata, dict) else {}
    repeat_rule = reminder_meta.get("repeat") if isinstance(reminder_meta, dict) else None
    if repeat_rule:
        repeat_type = str(repeat_rule.get("type") or "").title()
        meta = f"{meta} · {repeat_type}"
    return meta


def _normalize_repeat_day_indexes(alarm: dict[str, Any]) -> list[int]:
    repeat_days = alarm.get("repeat_days")
    normalized = _coerce_day_index_list(repeat_days)
    if normalized:
        return normalized
    days_value = alarm.get("days")
    return _coerce_day_index_list(days_value)


def _coerce_day_index_list(value: Any) -> list[int]:
    if value is None:
        return []
    if isinstance(value, list):
        indexes: list[int] = []
        for item in value:
            if isinstance(item, int):
                indexes.append(item % 7)
            else:
                parsed = parse_day_tokens(str(item))
                if parsed:
                    indexes.extend(parsed)
        return sorted({idx % 7 for idx in indexes})
    if isinstance(value, str):
        parsed = parse_day_tokens(value)
        return parsed or []
    if isinstance(value, int | float):
        return [int(value) % 7]
    return []


def _format_info_text(text: str) -> str:
    paragraphs: list[str] = []
    blocks = text.split("\n\n")
    for block in blocks:
        lines = [line.strip() for line in block.split("\n") if line.strip()]
        if not lines:
            continue
        safe_block = "<br />".join(html_escape(line) for line in lines)
        paragraphs.append(f"<p>{safe_block}</p>")
    if not paragraphs:
        paragraphs.append(f"<p>{html_escape(text)}</p>")
    return "".join(paragraphs)


def _render_badge(icon_key: str, label: str) -> str:
    icon = ICON_MAP.get(icon_key, "&#9679;")
    safe_label = html_escape(label)
    interactive = icon_key in {
        "help",
        "config",
        "alarm",
        "alarm_ringing",
        "reminder",
        "reminder_active",
        "calendar",
        "update",
    }
    action = None
    if icon_key == "help":
        action = "show_help"
    elif icon_key == "config":
        action = "show_config"
    elif icon_key.startswith("alarm"):
        action = "show_alarms"
    elif icon_key.startswith("reminder"):
        action = "show_reminders"
    elif icon_key == "calendar":
        action = "show_calendar"
    elif icon_key == "update":
        action = "trigger_update"
    attrs = ['class="overlay-badge"', f'aria-label="{safe_label}"']
    if interactive and action:
        attrs.append('role="button"')
        attrs.append('tabindex="0"')
        attrs.append(f'data-badge-action="{action}"')
    badge_html = (
        f"<span {' '.join(attrs)}>"
        f'<span class="overlay-badge__icon" aria-hidden="true">{icon}</span>'
        f"<span>{safe_label}</span>"
        "</span>"
    )
    return badge_html


def _render_earmuffs_badge(enabled: bool) -> str:
    icon = ICON_MAP.get("earmuffs", "&#127911;")
    safe_label = html_escape("Earmuffs")
    classes = ["overlay-badge"]
    if enabled:
        classes.append("overlay-badge--earmuffs-enabled")
    class_attr = " ".join(classes)
    badge_html = (
        f'<span class="{class_attr}" role="button" tabindex="0" '
        f'data-badge-action="toggle_earmuffs" aria-label="{safe_label}">'
        f'<span class="overlay-badge__icon" aria-hidden="true">{icon}</span>'
        f"<span>{safe_label}</span>"
        "</span>"
    )
    return badge_html


def _extract_active_timers(snapshot: OverlaySnapshot, limit: int = 4) -> list[dict[str, Any]]:
    now = time.time()
    timers: list[dict[str, Any]] = []
    for item in snapshot.timers:
        if not isinstance(item, dict):
            continue
        target_raw = item.get("next_fire") or item.get("target")
        target_ts = _parse_timestamp(target_raw)
        if target_ts is None:
            continue
        if target_ts <= now:
            continue
        label = str(item.get("label") or item.get("name") or "Timer")
        event_id = None
        event = item.get("event")
        if isinstance(event, dict) and event.get("id") is not None:
            event_id = str(event["id"])
        elif item.get("id") is not None:
            event_id = str(item["id"])
        entry: dict[str, Any] = {"label": label, "target": target_ts}
        if event_id:
            entry["id"] = event_id
        timers.append(entry)
    timers.sort(key=lambda entry: entry["target"])
    return timers[:limit]


def _extract_event_id(payload: dict[str, Any] | None) -> str | None:
    if not isinstance(payload, dict):
        return None
    event = payload.get("event")
    if isinstance(event, dict) and event.get("id") is not None:
        return str(event["id"])
    event_id = payload.get("id")
    if event_id is None:
        return None
    return str(event_id)


def _compute_timer_positions(
    timers: Sequence[dict[str, Any]],
    *,
    reserved_slots: int = 0,
) -> dict[str, str]:
    now = time.time()
    entries: list[tuple[str, float]] = []
    for item in timers:
        if not isinstance(item, dict):
            continue
        target_raw = item.get("next_fire") or item.get("target")
        target_ts = _parse_timestamp(target_raw)
        if target_ts is None or target_ts <= now:
            continue
        event_id = item.get("id")
        if event_id is None:
            continue
        entries.append((str(event_id), target_ts))
    if not entries:
        return {}
    entries.sort(key=lambda entry: entry[1])
    total_slots = len(entries) + max(0, reserved_slots)
    count = min(max(total_slots, len(entries)), max(TIMER_POSITION_MAP))
    positions = TIMER_POSITION_MAP.get(count, TIMER_POSITION_MAP[max(TIMER_POSITION_MAP)])
    mapping: dict[str, str] = {}
    for idx, (event_id, _) in enumerate(entries[: len(positions)]):
        mapping[event_id] = positions[idx]
    return mapping


def _filter_upcoming_alarms(alarms: Iterable[dict[str, Any]] | None) -> list[dict[str, Any]]:
    if not alarms:
        return []
    now = time.time()
    upcoming: list[dict[str, Any]] = []
    for item in alarms:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status") or "").lower()
        if status == "paused":
            continue
        next_fire = item.get("next_fire")
        ts = _parse_timestamp(next_fire)
        if ts is None:
            continue
        if ts <= now:
            continue
        upcoming.append(item)
    upcoming.sort(key=lambda entry: _parse_timestamp(entry.get("next_fire")) or 0)
    return upcoming


def _filter_upcoming_reminders(reminders: Iterable[dict[str, Any]] | None) -> list[dict[str, Any]]:
    if not reminders:
        return []
    now = time.time()
    entries: list[dict[str, Any]] = []
    for item in reminders:
        if not isinstance(item, dict):
            continue
        next_fire = item.get("next_fire")
        ts = _parse_timestamp(next_fire)
        if ts is None or ts <= now:
            continue
        entries.append(item)
    entries.sort(key=lambda entry: _parse_timestamp(entry.get("next_fire")) or 0)
    return entries


def _parse_timestamp(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, int | float):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def _parse_datetime_value(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt
    return None


def _event_label(payload: dict[str, Any] | None, *, default: str) -> str:
    if not isinstance(payload, dict):
        return default
    event = payload.get("event")
    if isinstance(event, dict):
        label = event.get("label") or event.get("name")
        if label:
            return str(label)
    return default
