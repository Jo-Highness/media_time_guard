"""Central logic for Media Time Guard.

The :class:`PersonGuard` owns all runtime state for a single person:
time accumulation, lock enforcement, warnings, daily reset and persistence.

It is implemented as a :class:`DataUpdateCoordinator` so the entities can use
the lightweight ``CoordinatorEntity`` plumbing.  The coordinator is driven by
three redundant sources:

* ``async_track_state_change_event`` on every assigned media player – reacts
  instantly when a player starts/stops playing (and re-stops it while locked).
* ``DataUpdateCoordinator`` periodic poll (:data:`POLL_INTERVAL`) – keeps the
  sensor live, advances accumulation incrementally and acts as a backup that
  re-stops a player should an event ever be missed.
* ``async_track_time_change`` at the configured reset time – performs the
  precise daily reset.

Only the literal media-player state ``playing`` is counted; every other state
(``paused``, ``buffering``, ``idle``, ``on``, ``off``, ``unavailable`` …) is not.

All mutating paths run under a per-person ``asyncio.Lock`` to avoid races
between events, the poll and the reset.
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from datetime import date, datetime, time, timedelta
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.components.media_player import MediaPlayerEntityFeature
from homeassistant.const import ATTR_ENTITY_ID, ATTR_SUPPORTED_FEATURES
from homeassistant.core import Context, Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, Unauthorized
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_change,
)
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util, slugify

from .const import (
    ACTION_EXTEND_TIME,
    ACTION_RESET_PERSON,
    ACTION_SET_BLOCKED,
    ACTION_SET_EXTRA_MINUTES,
    ACTION_SET_SUSPENDED,
    ATTR_BUDGET_MINUTES,
    ATTR_EFFECTIVE_BUDGET_MINUTES,
    ATTR_EXTRA_MINUTES_TODAY,
    ATTR_IS_BLOCKED,
    ATTR_IS_LOCKED,
    ATTR_IS_PLAYING,
    ATTR_IS_SUSPENDED,
    ATTR_LAST_RESET,
    ATTR_PLAYERS,
    ATTR_REMAINING_MINUTES,
    ATTR_STATUS,
    ATTR_USED_MINUTES,
    ATTR_WARNED_TODAY,
    ATTR_WEEKDAY,
    CONF_ALLOWED_USERS,
    CONF_BUDGETS,
    CONF_NAME,
    CONF_PLAYERS,
    CONF_RESET_TIME,
    CONF_RESTRICT_CHANGES,
    CONF_TTS_ENTITY,
    CONF_TTS_MESSAGE,
    CONF_WARNING_ENABLED,
    CONF_WARNING_MEDIA_ID,
    CONF_WARNING_MEDIA_TYPE,
    CONF_WARNING_METHOD,
    CONF_WARNING_THRESHOLD,
    DEFAULT_RESET_TIME,
    DEFAULT_WARNING_MEDIA_TYPE,
    DEFAULT_WARNING_THRESHOLD,
    DOMAIN,
    POLL_INTERVAL,
    STATE_PLAYING,
    STATUS_AVAILABLE,
    STATUS_BLOCKED,
    STATUS_PLAYING,
    STATUS_SUSPENDED,
    STATUS_USED_UP,
    STORAGE_KEY_PREFIX,
    STORAGE_VERSION,
    WARNING_METHOD_MEDIA,
    WARNING_METHOD_TTS,
    default_tts_message,
)

if TYPE_CHECKING:
    from . import MediaTimeGuardConfigEntry

_LOGGER = logging.getLogger(__name__)

MP_DOMAIN = "media_player"
SERVICE_MEDIA_STOP = "media_stop"
SERVICE_MEDIA_PAUSE = "media_pause"
SERVICE_TURN_OFF = "turn_off"
SERVICE_PLAY_MEDIA = "play_media"
ATTR_MEDIA_CONTENT_ID = "media_content_id"
ATTR_MEDIA_CONTENT_TYPE = "media_content_type"
ATTR_MEDIA_ANNOUNCE = "announce"

# How to silence a player, best option first.
STOP_ACTIONS = (
    (MediaPlayerEntityFeature.STOP, SERVICE_MEDIA_STOP),
    (MediaPlayerEntityFeature.PAUSE, SERVICE_MEDIA_PAUSE),
    (MediaPlayerEntityFeature.TURN_OFF, SERVICE_TURN_OFF),
)

TTS_DOMAIN = "tts"
SERVICE_TTS_SPEAK = "speak"
ATTR_MEDIA_PLAYER_ENTITY_ID = "media_player_entity_id"
ATTR_MESSAGE = "message"

ISSUE_MISSING_ENTITIES = "missing_entities"
ISSUE_UNSTOPPABLE_PLAYERS = "unstoppable_players"


def missing_entities_issue_id(entry_id: str) -> str:
    """Return the repair issue id used for ``entry_id``."""
    return f"{ISSUE_MISSING_ENTITIES}_{entry_id}"


def unstoppable_players_issue_id(entry_id: str) -> str:
    """Return the repair issue id for players that cannot be stopped."""
    return f"{ISSUE_UNSTOPPABLE_PLAYERS}_{entry_id}"


def _parse_reset_time(value: str) -> time:
    """Parse a ``HH:MM[:SS]`` string into a :class:`datetime.time`."""
    try:
        parts = [int(p) for p in value.split(":")]
        while len(parts) < 3:
            parts.append(0)
        return time(parts[0], parts[1], parts[2])
    except (ValueError, IndexError):
        _LOGGER.warning("Invalid reset_time %r, falling back to midnight", value)
        return time(0, 0, 0)


def _is_plain_audio(media_type: str, media_id: str) -> bool:
    """Return True for a sound file/URL, the only content players can announce."""
    return (media_type == "music" or media_type.startswith("audio/")) and media_id.startswith(
        ("http://", "https://", "/", "media-source://")
    )


def guard_store(hass: HomeAssistant, entry_id: str) -> Store:
    """Return the store holding the runtime state of one person."""
    return Store(hass, STORAGE_VERSION, f"{STORAGE_KEY_PREFIX}{entry_id}")


class PersonGuard(DataUpdateCoordinator[dict]):
    """Track and enforce media time for a single person."""

    config_entry: MediaTimeGuardConfigEntry

    def __init__(self, hass: HomeAssistant, entry: MediaTimeGuardConfigEntry) -> None:
        """Initialise the guard for ``entry``."""
        self.entry = entry
        self._config = {**entry.data, **entry.options}
        name = self._config.get(CONF_NAME, entry.title or entry.entry_id)
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {name}",
            update_interval=POLL_INTERVAL,
        )
        self._store: Store = guard_store(hass, entry.entry_id)
        self._saved: dict | None = None
        self._lock = asyncio.Lock()
        self._unsubs: list = []

        # --- runtime state (persisted) ---
        self._media_date: date | None = None
        self._accumulated_seconds: float = 0.0
        self._is_locked: bool = False
        self._is_suspended: bool = False
        # Permanent block "until further notice": not a daily counter, so it
        # is deliberately left untouched by _do_reset.
        self._is_blocked: bool = False
        self._warned_today: bool = False
        self._extra_minutes: int = 0
        self._last_reset: str | None = None

        # --- runtime state (transient) ---
        self._active: bool = False
        self._checkpoint: datetime | None = None
        self._missing_entities: list[str] | None = None
        self._unstoppable: set[str] = set()

    # ------------------------------------------------------------------
    # Config accessors
    # ------------------------------------------------------------------
    @property
    def person_name(self) -> str:
        return self._config.get(CONF_NAME, self.entry.title or self.entry.entry_id)

    @property
    def slug(self) -> str:
        return slugify(self.person_name)

    @property
    def players(self) -> list[str]:
        return list(self._config.get(CONF_PLAYERS, []))

    @property
    def reset_time(self) -> time:
        return _parse_reset_time(self._config.get(CONF_RESET_TIME, DEFAULT_RESET_TIME))

    @property
    def warning_enabled(self) -> bool:
        return bool(self._config.get(CONF_WARNING_ENABLED, False))

    @property
    def warning_threshold(self) -> int:
        return int(self._config.get(CONF_WARNING_THRESHOLD, DEFAULT_WARNING_THRESHOLD))

    @property
    def warning_method(self) -> str:
        return self._config.get(CONF_WARNING_METHOD, WARNING_METHOD_TTS)

    @property
    def tts_entity(self) -> str | None:
        return self._config.get(CONF_TTS_ENTITY) or None

    @property
    def tts_message_template(self) -> str:
        """Configured announcement, or the default for the HA UI language."""
        return self._config.get(CONF_TTS_MESSAGE) or default_tts_message(self.hass.config.language)

    @property
    def restrict_changes(self) -> bool:
        return bool(self._config.get(CONF_RESTRICT_CHANGES, False))

    @property
    def allowed_users(self) -> frozenset[str]:
        return frozenset(self._config.get(CONF_ALLOWED_USERS) or ())

    def budget_minutes_for(self, weekday_index: int) -> int:
        budgets = self._config.get(CONF_BUDGETS, {}) or {}
        return int(budgets.get(str(weekday_index), 0))

    # ------------------------------------------------------------------
    # Derived values
    # ------------------------------------------------------------------
    @property
    def _budget_minutes_today(self) -> int:
        media_date = self._media_date or dt_util.now().date()
        return self.budget_minutes_for(media_date.weekday())

    @property
    def _effective_budget_seconds(self) -> float:
        return (self._budget_minutes_today + self._extra_minutes) * 60.0

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    async def async_setup(self) -> None:
        """Restore persisted state and start listeners."""
        await self._async_restore()

        # React to player state changes (instant enforcement).
        self._unsubs.append(
            async_track_state_change_event(self.hass, self.players, self._handle_state_event)
        )
        # Precise daily reset.
        reset = self.reset_time
        self._unsubs.append(
            async_track_time_change(
                self.hass,
                self._handle_reset,
                hour=reset.hour,
                minute=reset.minute,
                second=reset.second,
            )
        )

        # Initial evaluation: this picks up a player that is already playing
        # at startup so counting resumes immediately.
        await self.async_config_entry_first_refresh()

    async def async_shutdown(self) -> None:
        """Cancel listeners and flush state to disk.

        Called exactly once on unload: ``DataUpdateCoordinator`` registers it
        via ``config_entry.async_on_unload`` because we pass ``config_entry``.
        """
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        async with self._lock:
            await self._store.async_save(self._build_storage_data())
        # Stop the periodic poll / debouncer of the base coordinator as well.
        await super().async_shutdown()

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------
    def _build_storage_data(self) -> dict:
        return {
            "media_date": self._media_date.isoformat() if self._media_date else None,
            "accumulated_seconds": round(self._accumulated_seconds, 3),
            "is_locked": self._is_locked,
            "is_suspended": self._is_suspended,
            "is_blocked": self._is_blocked,
            "warned_today": self._warned_today,
            "extra_minutes": self._extra_minutes,
            "last_reset": self._last_reset,
        }

    async def _async_restore(self) -> None:
        """Load persisted state, resetting if we crossed a day boundary."""
        now_local = dt_util.now()
        current_media_date = self._current_media_date(now_local)

        stored = await self._store.async_load()
        if not stored:
            self._do_reset(current_media_date)
            _LOGGER.debug("%s: no stored state, starting fresh", self.person_name)
            return

        # The permanent block survives the day boundary, so read it before
        # the date check (stores from <= 1.2.x have no key -> not blocked).
        is_blocked = bool(stored.get("is_blocked", False))

        stored_date_raw = stored.get("media_date")
        stored_date = date.fromisoformat(stored_date_raw) if stored_date_raw else None

        if stored_date == current_media_date:
            # Same media day: restore everything and keep counting.
            self._media_date = stored_date
            self._accumulated_seconds = float(stored.get("accumulated_seconds", 0.0))
            self._is_locked = bool(stored.get("is_locked", False))
            self._is_suspended = bool(stored.get("is_suspended", False))
            self._warned_today = bool(stored.get("warned_today", False))
            self._extra_minutes = int(stored.get("extra_minutes", 0))
            self._last_reset = stored.get("last_reset")
            _LOGGER.debug(
                "%s: restored %.0fs used, locked=%s, suspended=%s",
                self.person_name,
                self._accumulated_seconds,
                self._is_locked,
                self._is_suspended,
            )
        else:
            # HA was off across the reset boundary -> start a clean day.
            self._do_reset(current_media_date)
            _LOGGER.debug(
                "%s: stored day %s != current %s, reset",
                self.person_name,
                stored_date,
                current_media_date,
            )
        self._is_blocked = is_blocked
        if is_blocked:
            _LOGGER.debug("%s: restored permanent block", self.person_name)

    # ------------------------------------------------------------------
    # Media-day helpers
    # ------------------------------------------------------------------
    def _current_media_date(self, now_local: datetime) -> date:
        """Return the media day for ``now_local`` honouring the reset time."""
        reset = self.reset_time
        if now_local.time() < reset:
            return (now_local - timedelta(days=1)).date()
        return now_local.date()

    def _do_reset(self, new_media_date: date) -> None:
        """Reset all daily counters for ``new_media_date``."""
        self._media_date = new_media_date
        self._accumulated_seconds = 0.0
        self._is_locked = False
        self._is_suspended = False
        self._warned_today = False
        self._extra_minutes = 0
        self._last_reset = dt_util.utcnow().isoformat()
        self._checkpoint = None

    # ------------------------------------------------------------------
    # Player helpers
    # ------------------------------------------------------------------
    def _playing_players(self) -> list[str]:
        playing = []
        for entity_id in self.players:
            state = self.hass.states.get(entity_id)
            if state is not None and state.state == STATE_PLAYING:
                playing.append(entity_id)
        return playing

    def _any_player_playing(self) -> bool:
        return bool(self._playing_players())

    # ------------------------------------------------------------------
    # Core evaluation (must be called while holding self._lock)
    # ------------------------------------------------------------------
    def _collect(self, now: datetime) -> dict:
        """Advance state and return the snapshot for the entities."""
        self._tick(now)
        self._reevaluate_locked()
        self._enforce()
        self._rearm_warning()
        self._maybe_warn()
        # Only write when something changed: the poll runs every 20 seconds and
        # would otherwise wear out SD cards while nothing is playing.
        storage_data = self._build_storage_data()
        if storage_data != self._saved:
            self._saved = storage_data
            self._store.async_delay_save(self._build_storage_data, 1)
        return self._snapshot()

    def _tick(self, now: datetime) -> None:
        """Advance accumulation and active membership up to ``now``."""
        now_local = dt_util.as_local(now)
        media_date = self._current_media_date(now_local)

        if media_date != self._media_date:
            # Crossed the reset boundary while running; discard the small
            # pre-boundary fragment and start the new day cleanly.
            _LOGGER.info("%s: media day rolled over to %s, resetting", self.person_name, media_date)
            self._do_reset(media_date)

        if self._is_blocked:
            # Blocked: nothing is counted. Drop the checkpoint so counting
            # restarts fresh after unblocking and the block is never billed.
            self._active = self._any_player_playing()
            self._checkpoint = None
            return

        if self._active and self._checkpoint is not None:
            delta = (now - self._checkpoint).total_seconds()
            if delta > 0:
                self._accumulated_seconds += delta
            self._checkpoint = now

        # Recompute whether at least one player is currently playing.
        if self._any_player_playing():
            if not self._active or self._checkpoint is None:
                self._checkpoint = now
            self._active = True
        else:
            self._active = False
            self._checkpoint = None

    def _enforce(self) -> None:
        """Lock and stop players once the budget is exhausted.

        A permanent block takes precedence over suspension and budget: it
        stops every playing player but leaves ``is_locked`` (budget
        exhausted) untouched.
        """
        if self._is_blocked:
            playing = self._playing_players()
            if playing:
                _LOGGER.info("%s: blocked, stopping players %s", self.person_name, playing)
                self._stop_players(playing)
            return

        if self._is_suspended:
            return

        effective = self._effective_budget_seconds
        if (effective <= 0 or self._accumulated_seconds >= effective) and not self._is_locked:
            self._is_locked = True
            _LOGGER.info(
                "%s: budget exhausted (used=%.0fs, budget=%.0fs) -> locked",
                self.person_name,
                self._accumulated_seconds,
                effective,
            )

        if self._is_locked:
            playing = self._playing_players()
            if playing:
                _LOGGER.info("%s: locked, stopping players %s", self.person_name, playing)
                self._stop_players(playing)

    def _features(self, entity_id: str) -> MediaPlayerEntityFeature:
        """Return the player's features; one that reports none is assumed to know STOP."""
        state = self.hass.states.get(entity_id)
        value = state.attributes.get(ATTR_SUPPORTED_FEATURES) if state else None
        return MediaPlayerEntityFeature.STOP if value is None else MediaPlayerEntityFeature(value)

    def _stop_players(self, playing: list[str]) -> None:
        """Silence ``playing`` with whatever each player supports.

        Home Assistant rejects a whole ``media_stop`` call if a single target
        lacks STOP, so players are grouped by the action they support. Players
        supporting none of them get a call of their own (it fails and is
        logged, but no longer keeps the others playing) plus a repair issue.
        """
        groups: dict[str, list[str]] = {}
        unstoppable: list[str] = []
        for entity_id in playing:
            features = self._features(entity_id)
            for feature, service in STOP_ACTIONS:
                if feature in features:
                    groups.setdefault(service, []).append(entity_id)
                    break
            else:
                unstoppable.append(entity_id)
        for service, players in groups.items():
            self._call_service_in_background(MP_DOMAIN, service, {ATTR_ENTITY_ID: players})
        for entity_id in unstoppable:
            self._call_service_in_background(
                MP_DOMAIN, SERVICE_MEDIA_STOP, {ATTR_ENTITY_ID: [entity_id]}
            )
        self._report_unstoppable(playing, unstoppable)

    def _report_unstoppable(self, playing: list[str], unstoppable: list[str]) -> None:
        """Keep the repair issue for players that ignore the lock up to date."""
        current = (self._unstoppable - set(playing)) | set(unstoppable)
        if current == self._unstoppable:
            return
        self._unstoppable = current
        issue_id = unstoppable_players_issue_id(self.config_entry.entry_id)
        if not current:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_UNSTOPPABLE_PLAYERS,
            translation_placeholders={
                "name": self.person_name,
                "entities": ", ".join(sorted(current)),
            },
        )

    def _maybe_warn(self) -> None:
        """Emit the one-time low-time warning when appropriate."""
        if (
            not self.warning_enabled
            or self._is_blocked
            or self._is_locked
            or self._is_suspended
            or self._warned_today
        ):
            return

        effective = self._effective_budget_seconds
        remaining = effective - self._accumulated_seconds
        threshold = self.warning_threshold * 60
        playing = self._playing_players()

        if 0 < remaining <= threshold and playing:
            self._warned_today = True
            remaining_minutes = max(1, round(remaining / 60))
            _LOGGER.info(
                "%s: %d min left -> warning on %s",
                self.person_name,
                remaining_minutes,
                playing,
            )
            self._send_warning(playing, remaining_minutes)

    def _send_warning(self, players: list[str], remaining_minutes: int) -> None:
        """Play the configured warning on the given players."""
        if self.warning_method == WARNING_METHOD_MEDIA:
            media_id = self._config.get(CONF_WARNING_MEDIA_ID)
            if not media_id:
                _LOGGER.warning("%s: warning media id not configured", self.person_name)
                return
            media_type = self._config.get(CONF_WARNING_MEDIA_TYPE) or DEFAULT_WARNING_MEDIA_TYPE
            # Announce where possible: the sound is mixed in and the audiobook
            # continues, instead of being replaced by the warning sound.
            announce = [
                entity_id
                for entity_id in players
                if _is_plain_audio(media_type, media_id)
                and MediaPlayerEntityFeature.MEDIA_ANNOUNCE in self._features(entity_id)
            ]
            replace = [entity_id for entity_id in players if entity_id not in announce]
            data = {ATTR_MEDIA_CONTENT_ID: media_id, ATTR_MEDIA_CONTENT_TYPE: media_type}
            if announce:
                self._call_service_in_background(
                    MP_DOMAIN,
                    SERVICE_PLAY_MEDIA,
                    {ATTR_ENTITY_ID: announce, **data, ATTR_MEDIA_ANNOUNCE: True},
                )
            if replace:
                self._call_service_in_background(
                    MP_DOMAIN, SERVICE_PLAY_MEDIA, {ATTR_ENTITY_ID: replace, **data}
                )
            return

        # TTS path
        tts_entity = self.tts_entity
        if not tts_entity:
            _LOGGER.warning("%s: TTS entity not configured", self.person_name)
            return
        message_template = self.tts_message_template
        try:
            message = message_template.format(minutes=remaining_minutes)
        except (KeyError, IndexError, ValueError):
            message = message_template
        self._call_service_in_background(
            TTS_DOMAIN,
            SERVICE_TTS_SPEAK,
            {
                ATTR_ENTITY_ID: tts_entity,
                ATTR_MEDIA_PLAYER_ENTITY_ID: players,
                ATTR_MESSAGE: message,
            },
        )

    def _call_service_in_background(self, domain: str, service: str, data: dict) -> None:
        """Run a service call as an entry background task and log failures."""
        self.config_entry.async_create_background_task(
            self.hass,
            self._async_call_service(domain, service, data),
            f"{DOMAIN} {self.person_name} {domain}.{service}",
        )

    async def _async_call_service(self, domain: str, service: str, data: dict) -> None:
        try:
            await self.hass.services.async_call(domain, service, data, blocking=True)
        except HomeAssistantError as err:
            _LOGGER.warning(
                "%s: calling %s.%s for %s failed: %s",
                self.person_name,
                domain,
                service,
                data.get(ATTR_ENTITY_ID),
                err,
            )
        except Exception:
            _LOGGER.exception(
                "%s: unexpected error calling %s.%s", self.person_name, domain, service
            )

    def _create_task(self, target: Coroutine[Any, Any, None], name: str) -> None:
        """Run an internal refresh as a task bound to the config entry."""
        self.config_entry.async_create_task(
            self.hass, target, f"{DOMAIN} {self.person_name} {name}"
        )

    # ------------------------------------------------------------------
    # Repairs: assigned entities that no longer exist
    # ------------------------------------------------------------------
    def _find_missing_entities(self) -> list[str]:
        registry = er.async_get(self.hass)
        candidates = list(self.players)
        if self.warning_enabled and self.warning_method == WARNING_METHOD_TTS and self.tts_entity:
            candidates.append(self.tts_entity)
        return [
            entity_id
            for entity_id in candidates
            if self.hass.states.get(entity_id) is None and registry.async_get(entity_id) is None
        ]

    @callback
    def async_check_missing_entities(self) -> None:
        """Create or clear the repair issue for missing players / TTS entity.

        Only runs once Home Assistant has started, so entities that are still
        being set up at boot are not reported.
        """
        if not self.hass.is_running:
            return
        missing = self._find_missing_entities()
        if missing == self._missing_entities:
            return
        self._missing_entities = missing
        issue_id = missing_entities_issue_id(self.config_entry.entry_id)
        if not missing:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        _LOGGER.warning("%s: assigned entities not found: %s", self.person_name, ", ".join(missing))
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_MISSING_ENTITIES,
            translation_placeholders={
                "name": self.person_name,
                "entities": ", ".join(missing),
            },
        )

    @property
    def status(self) -> str:
        """Return the one-word status, in order of precedence."""
        if self._is_blocked:
            return STATUS_BLOCKED
        if self._is_suspended:
            return STATUS_SUSPENDED
        if self._is_locked:
            return STATUS_USED_UP
        return STATUS_PLAYING if self._active else STATUS_AVAILABLE

    # ------------------------------------------------------------------
    # Snapshot for entities
    # ------------------------------------------------------------------
    def _snapshot(self) -> dict:
        effective = self._effective_budget_seconds
        remaining = max(0.0, effective - self._accumulated_seconds)
        return {
            ATTR_BUDGET_MINUTES: self._budget_minutes_today,
            ATTR_EFFECTIVE_BUDGET_MINUTES: self._budget_minutes_today + self._extra_minutes,
            ATTR_USED_MINUTES: round(self._accumulated_seconds / 60, 1),
            ATTR_REMAINING_MINUTES: round(remaining / 60, 1),
            ATTR_WEEKDAY: (self._media_date or dt_util.now().date()).weekday(),
            ATTR_IS_PLAYING: self._active,
            ATTR_IS_LOCKED: self._is_locked,
            ATTR_IS_SUSPENDED: self._is_suspended,
            ATTR_IS_BLOCKED: self._is_blocked,
            ATTR_EXTRA_MINUTES_TODAY: self._extra_minutes,
            ATTR_WARNED_TODAY: self._warned_today,
            ATTR_LAST_RESET: self._last_reset,
            ATTR_PLAYERS: self.players,
            ATTR_STATUS: self.status,
        }

    # ------------------------------------------------------------------
    # DataUpdateCoordinator hook (periodic poll)
    # ------------------------------------------------------------------
    async def _async_update_data(self) -> dict:
        self.async_check_missing_entities()
        async with self._lock:
            return self._collect(dt_util.utcnow())

    # ------------------------------------------------------------------
    # Event handlers
    # ------------------------------------------------------------------
    @callback
    def _handle_state_event(self, event: Event) -> None:
        self._create_task(self._async_event_refresh(), "state change")

    async def _async_event_refresh(self) -> None:
        async with self._lock:
            data = self._collect(dt_util.utcnow())
        self.async_set_updated_data(data)

    @callback
    def _handle_reset(self, now: datetime) -> None:
        self._create_task(self._async_reset_refresh(), "daily reset")

    async def _async_reset_refresh(self) -> None:
        async with self._lock:
            now = dt_util.utcnow()
            self._do_reset(self._current_media_date(dt_util.as_local(now)))
            data = self._collect(now)
        _LOGGER.info("%s: daily reset performed", self.person_name)
        self.async_set_updated_data(data)

    # ------------------------------------------------------------------
    # Access control
    # ------------------------------------------------------------------
    async def _async_check_permission(self, context: Context, action: str) -> None:
        """Raise :class:`Unauthorized` if ``context`` may not change this person.

        With ``restrict_changes`` enabled only these callers are allowed:
        calls without a user (automations, time triggers, the system), active
        admins and the active users listed in ``allowed_users``. Unknown or
        inactive users are refused (fail closed). Admins are always allowed
        because they can switch the restriction off anyway.
        """
        if not self.restrict_changes:
            return
        user_id = context.user_id
        if user_id is None:
            return
        user = await self.hass.auth.async_get_user(user_id)
        if user is not None and user.is_active and (user.is_admin or user_id in self.allowed_users):
            return
        _LOGGER.warning(
            "%s: %s refused for user %s (%s) - not allowed to change media time",
            self.person_name,
            action,
            user.name if user is not None else "<unknown>",
            user_id,
        )
        raise Unauthorized(
            context=context,
            user_id=user_id,
            config_entry_id=self.entry.entry_id,
            permission=action,
        )

    # ------------------------------------------------------------------
    # Public actions (services / entities)
    #
    # Every action takes the caller's ``context`` as a mandatory keyword so
    # no write path can skip the permission check (checked before any state
    # is touched).
    # ------------------------------------------------------------------
    async def async_extend_time(self, minutes: int, *, context: Context) -> None:
        """Add ``minutes`` of extra budget for today."""
        await self._async_check_permission(context, ACTION_EXTEND_TIME)
        async with self._lock:
            self._extra_minutes = max(0, self._extra_minutes + int(minutes))
            data = self._collect(dt_util.utcnow())
        _LOGGER.info(
            "%s: extended by %d min (extra now %d)",
            self.person_name,
            minutes,
            self._extra_minutes,
        )
        self.async_set_updated_data(data)

    async def async_set_extra_minutes(self, minutes: int, *, context: Context) -> None:
        """Set the absolute number of extra minutes for today."""
        await self._async_check_permission(context, ACTION_SET_EXTRA_MINUTES)
        async with self._lock:
            self._extra_minutes = max(0, int(minutes))
            data = self._collect(dt_util.utcnow())
        self.async_set_updated_data(data)

    async def async_set_suspended(self, suspended: bool, *, context: Context) -> None:
        """Suspend or resume enforcement for today."""
        await self._async_check_permission(context, ACTION_SET_SUSPENDED)
        async with self._lock:
            self._is_suspended = bool(suspended)
            data = self._collect(dt_util.utcnow())
        _LOGGER.info("%s: suspended=%s", self.person_name, suspended)
        self.async_set_updated_data(data)

    async def async_set_blocked(self, blocked: bool, *, context: Context) -> None:
        """Block or unblock all players of the person until further notice."""
        await self._async_check_permission(context, ACTION_SET_BLOCKED)
        async with self._lock:
            now = dt_util.utcnow()
            # Book the time played up to now under the old flag (no-op when
            # unblocking, as nothing is counted while blocked).
            self._tick(now)
            self._is_blocked = bool(blocked)
            data = self._collect(now)
            # Save immediately: losing a block in the delayed-save window
            # would fail open.
            await self._store.async_save(self._build_storage_data())
        _LOGGER.info("%s: blocked=%s", self.person_name, blocked)
        self.async_set_updated_data(data)

    async def async_reset_person(self, *, context: Context) -> None:
        """Manually reset the daily counters."""
        await self._async_check_permission(context, ACTION_RESET_PERSON)
        async with self._lock:
            now = dt_util.utcnow()
            self._do_reset(self._current_media_date(dt_util.as_local(now)))
            data = self._collect(now)
        _LOGGER.info("%s: manual reset", self.person_name)
        self.async_set_updated_data(data)

    def _reevaluate_locked(self) -> None:
        """Drop the lock if the (new) budget is no longer exhausted.

        Runs on every evaluation, so the lock is lifted after any budget
        increase: extra minutes, a higher weekday budget via the options (the
        entry reloads and restores ``is_locked`` from storage), etc.
        """
        if self._is_locked and self._effective_budget_seconds > self._accumulated_seconds:
            self._is_locked = False
            _LOGGER.info("%s: budget available again -> unlocked", self.person_name)

    def _rearm_warning(self) -> None:
        """Re-arm the one-time warning once remaining time is above the threshold again.

        Remaining time only grows when the budget is raised (extension or a
        higher weekday budget), so the warning fires again before the new end.
        """
        if not self._warned_today:
            return
        remaining = self._effective_budget_seconds - self._accumulated_seconds
        if remaining > self.warning_threshold * 60:
            self._warned_today = False
            _LOGGER.debug(
                "%s: budget raised above warning threshold -> warning re-armed", self.person_name
            )
