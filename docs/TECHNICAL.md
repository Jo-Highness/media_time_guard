# Media Time Guard — Technical Documentation

This document describes the internal architecture of the `media_time_guard` custom
integration. It targets developers and advanced users. The end-user guide lives in
[`user/`](user).

## 1. Goal

Limit and **enforce** the daily media (listening) time of a person across one or more
`media_player` entities. Enforcement must survive children actively trying to bypass it:
power-cycling speakers, restarting Home Assistant, "unavailable" phases, etc.

## 2. Component overview

```
custom_components/media_time_guard/
├── __init__.py        # async_setup (services), setup/unload, runtime_data
├── manifest.json      # integration metadata (config_flow, iot_class=calculated)
├── const.py           # keys, defaults, timings
├── config_flow.py     # 4-step config flow + mirrored options flow
├── coordinator.py     # PersonGuard: ALL runtime logic (the heart)
├── entity.py          # shared CoordinatorEntity base + DeviceInfo
├── sensor.py          # sensor.media_time_<person>_remaining / _used / _status
├── switch.py          # switch.media_time_<person>_suspend_today
├── number.py          # number.media_time_<person>_extend (absolute extra minutes)
├── button.py          # button.media_time_<person>_extend_15 / _extend_30
├── diagnostics.py     # redacted config entry diagnostics
├── icons.json         # entity and service icons
├── services.yaml      # service fields + selectors
├── strings.json       # base (English) UI strings
└── translations/      # de, en, es, fr, nb, el, ja
```

**One config entry == one person.** Multiple people = multiple entries. Each entry owns one
`PersonGuard` (a `DataUpdateCoordinator[dict]`, stored in `entry.runtime_data`) plus its
entities, grouped under one service device. Entities suggest the entity_id
`<platform>.media_time_<slug>_<suffix>` when first registered; afterwards the entity registry
keeps the ID (also across person renames). The entry's `unique_id` is never changed.

## 3. PersonGuard runtime state

Persisted (via `homeassistant.helpers.storage.Store`, key `media_time_guard.<entry_id>`):

| field | meaning |
|---|---|
| `media_date` | the current "media day" (ISO date) |
| `accumulated_seconds` | wall-clock seconds spent in `playing` today |
| `is_locked` | budget exhausted, enforcement active |
| `is_suspended` | enforcement suspended for today |
| `warned_today` | low-time warning already emitted |
| `extra_minutes` | extra budget granted today |
| `last_reset` | UTC ISO timestamp of the last reset |

Transient:

| field | meaning |
|---|---|
| `_active` | at least one assigned player is currently `playing` |
| `_checkpoint` | UTC timestamp from which un-accounted play time is measured |

## 4. Time accounting (wall-clock, no double counting)

Counting is **wall-clock time during which at least one** assigned player is `playing`.
Simultaneous playback on several speakers is **not** double counted — `_active` is a single
boolean for the person.

Three redundant drivers update the state, all funnelling through `_collect(now)` while holding
a per-person `asyncio.Lock`:

1. **`async_track_state_change_event`** on every assigned player → `_async_event_refresh`.
   Reacts instantly to start/stop and to the player re-appearing.
2. **`DataUpdateCoordinator` poll** every `POLL_INTERVAL` (20 s) → `_async_update_data`.
   Advances accumulation incrementally (keeps the sensor live) and is a redundant backup that
   re-stops a player if an event was ever missed.
3. **`async_track_time_change`** at the reset time → `_async_reset_refresh`.

`_tick(now)`:

1. Compute the media day for `now`. If it differs from `media_date`, the reset boundary was
   crossed while running → `_do_reset` (the small pre-boundary fragment is discarded).
2. Otherwise, if `_active` with a `_checkpoint`, add `now - checkpoint` to `accumulated_seconds`
   and move the checkpoint to `now` (checkpointing prevents double counting).
3. Recompute `_active` from the live player states; (re)arm or clear `_checkpoint`.

Only the literal state `playing` counts. `paused`, `idle`, `buffering`, `off`, `unavailable`
do **not** — so a Sonos rebooting or going unavailable never accrues time and resumes
correctly afterwards.

## 5. Enforcement (`_enforce`, tamper resistance)

After every `_tick`, `_reevaluate_locked` first drops an existing lock if
`used < effective_budget` (budget raised by extra minutes or via the options, which reload the
entry and restore `is_locked` from storage). Then:

- If **not suspended** and (`effective_budget <= 0` **or** `used >= effective_budget`) →
  set `is_locked = True`. `effective_budget = (weekday_budget + extra_minutes) * 60`.
  A weekday budget of `0` therefore locks immediately at first play.
- While `is_locked` and not suspended, **all currently playing assigned players are stopped**.
  `_stop_players` groups them by the best action they support (`media_stop`, else `media_pause`,
  else `turn_off`): Home Assistant rejects a whole call if one target lacks the feature. Players
  supporting none of them raise the repair issue `unstoppable_players`.

Because enforcement runs on *every* state-change event **and** on the periodic poll:

- Turning a speaker off does **not** reset `used` (it just stops counting).
- `is_locked` is persisted, so it survives power cycles, `unavailable` phases and HA restarts.
- A locked speaker that is switched off and on again and starts playing is **immediately
  re-stopped** — the event listener fires, and the poll is a backup.

The lock is only released by: the daily reset, `reset_person`, or any budget increase such
that `used < new effective budget`. `suspend_today = True` skips enforcement while it is on.

## 6. Warning (`_maybe_warn`)

When `warning_enabled`, not locked, not suspended, `not warned_today`, a player is playing and
`0 < remaining <= threshold`: emit the warning **once** and set `warned_today = True`.
`_rearm_warning` clears `warned_today` again when the remaining time rises above the threshold
(budget increase), so the warning plays once more before the new end.

- **TTS:** `tts.speak` with the configured TTS entity, the playing players as
  `media_player_entity_id`, and the message template formatted with `{minutes}`. Without a
  configured text the default for `hass.config.language` is used (`const.DEFAULT_TTS_MESSAGES`).
- **Media:** `media_player.play_media` with the configured `media_content_id` / type on the
  playing players.
  Sound files (`music`/`audio/*` with a URL or media-source ID) use `announce: true` on players with
  `MEDIA_ANNOUNCE`, so the current playback resumes afterwards.

## 7. Reset (`_do_reset`)

At the configured reset time (default `00:00`) `async_track_time_change` zeroes
`accumulated_seconds`, clears `is_locked`, `warned_today`, `is_suspended`, sets
`extra_minutes = 0`, records `last_reset`, and selects the new weekday budget.

**Downtime across the reset:** on startup `_async_restore` compares the stored `media_date`
with the current media day (`_current_media_date`, honouring the reset time). If they differ
the day is reset; if they match, full state is restored and — if a player is already playing —
counting resumes on the first evaluation.

## 8. Concurrency

Every mutating path (`_async_update_data`, event refresh, reset, `extend_time`,
`set_extra_minutes`, `set_suspended`, `reset_person`) runs inside the per-person
`asyncio.Lock`, eliminating races between the event listener, the poll and the reset. Service
calls issued from the synchronous `_collect` path run as config-entry background tasks
(`entry.async_create_background_task`, `blocking=True` inside the task) and failures are
logged. Event/reset refreshes are entry tasks, so they are cancelled on unload. The guard's
`async_shutdown` (listeners + final save) runs once via the coordinator's `async_on_unload`.

## 8a. Services, repairs, diagnostics

- Services are registered in `async_setup` (`CONFIG_SCHEMA = config_entry_only_config_schema`)
  and resolve the target at call time: `config_entry_id`, or `person` matched against name,
  slug and entry title of loaded entries. Errors are translated `ServiceValidationError`s.
- A non-fixable repair issue `missing_entities_<entry_id>` is created when an assigned player or
  (with TTS warnings enabled) the TTS entity has neither a state nor a registry entry. Checked
  after HA has started and on every poll; it clears itself.
- `diagnostics.py` redacts names, entity IDs, texts and media IDs, and the allowed user ids.

## 8b. Access control (1.4.0, ADR f1d19c22)

- Options `restrict_changes` (bool, default `False`) and `allowed_users` (list of HA user ids),
  edited in the flow step `access`. Missing keys (entries from ≤ 1.3) read as "not restricted".
- The five public write actions of `PersonGuard` (`async_extend_time`, `async_set_extra_minutes`,
  `async_set_suspended`, `async_set_blocked`, `async_reset_person`) take a **mandatory
  keyword-only `context`**. Their first statement is `_async_check_permission(context, action)`,
  before the lock and before `_tick`, so a refused call has no side effect and a new caller that
  forgets the context fails with `TypeError` instead of silently bypassing the check.
- Rule (only when `restrict_changes`): `context.user_id is None` → allowed (automations, system);
  active user that `is_admin` or is in `allowed_users` → allowed; everything else (unknown,
  deleted, deactivated, other users) → `Unauthorized(context, user_id, config_entry_id,
  permission=<action>)` plus a `WARNING` log line.
- Services pass `call.context`. Entities pass `MediaTimeGuardEntity._action_context()`, which
  reads `self._context` (set by HA's `entity_service_call` via `async_set_context` right before
  the method runs) synchronously before the first `await` – with `PARALLEL_UPDATES = 0` a
  concurrent call could otherwise overwrite it. No context → `Unauthorized` (fail closed).
- The access form lists only active, non-system, non-admin users; stored ids that are no longer
  selectable are dropped from the default so the form never fails validation.

## 9. Validation

- `manifest.json`: `config_flow: true`, `iot_class: "calculated"`,
  `integration_type: "service"`, `after_dependencies: ["media_player", "tts"]`.
- Player-uniqueness across entries is validated in both the config flow (`async_step_user`) and
  the options flow (`async_step_init`).
- Translations cover all config/options steps, errors, the `warning_method` selector and the
  services. Norwegian uses the canonical HA code `nb` (Bokmål).
