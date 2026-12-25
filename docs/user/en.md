# Media Time Guard – User Guide (English)

Media Time Guard limits a person's daily media time on their media players (e.g. Sonos One)
and stops them once the daily budget is used up. Only the `playing` state of the assigned
players counts; other devices and apps are not covered.

## 1. Installation

**Via HACS (recommended)**
1. Open HACS → ⋮ menu → *Custom repositories*.
2. Add the repository URL, category **Integration**.
3. Search for *Media Time Guard* and download it.
4. Restart Home Assistant.

**Manual:** copy the `custom_components/media_time_guard/` folder into
`<config>/custom_components/` and restart HA.

## 2. Set up a person

*Settings → Devices & Services → Add integration → "Media Time Guard".*
One entry is created per person. The wizard has five steps:

1. **Person & players**
   - **Name**: e.g. `Luke` (must be unique).
   - **Media players**: one or more. A player may belong to only **one** person.
2. **Daily budgets**: minutes for Monday–Sunday. `0` = blocked all day.
3. **Warning** (optional): on/off, remaining-time threshold (minutes), method:
   - **TTS**: pick a TTS engine + announcement text. `{minutes}` is replaced by the minutes left.
   - **Media**: a media URL / content ID to play.
4. **Reset**: time of day the counter resets (default `00:00`).
5. **Access**: *Only admins and selected users may change* (default off) and optionally additionally allowed non-admin users.

Change later via the entry's **Configure** button.

## 3. What happens

- Time counts only while at least one assigned player is **playing**.
- Playing on several speakers at once is **not** double counted.
- When the budget is used up, all players are **stopped** and locked for the rest of the day.
  Power-cycling a speaker or restarting HA does **not** lift the lock.
- Shortly before the budget ends, a one-time warning is emitted (if enabled).

## 4. Entities per person

| Entity | Meaning |
|---|---|
| `sensor.media_time_<person>_remaining` | minutes left today |
| `sensor.media_time_<person>_used` | minutes used today (with long-term statistics) |
| `sensor.media_time_<person>_status` | `available`, `playing`, `used_up`, `suspended` or `blocked` |
| `switch.media_time_<person>_suspend_today` | suspend enforcement today (e.g. ill) |
| `switch.media_time_<person>_blocked` | block all of the person's speakers until further notice |
| `number.media_time_<person>_extend` | extra minutes today (absolute value) |
| `button.media_time_<person>_extend_15` / `_extend_30` | +15 / +30 minutes |

Sensor attributes include `budget_minutes`, `used_minutes`, `remaining_minutes`, `is_locked`,
`is_suspended`, `is_blocked`, `extra_minutes_today`, `warned_today`.

## 5. Common tasks

- **Grant more time:** press the +15/+30 button, set the number entity, or call
  `media_time_guard.extend_time` with `person` and `minutes`.
- **No limit today (child ill):** turn on the *Suspend Today* switch or call
  `media_time_guard.suspend_today` with `suspended: true`.
- **Block the speakers until further notice:** turn on the *Blocked* switch or call
  `media_time_guard.set_blocked` with `blocked: true`. Any playback is stopped right away –
  across midnight and restarts – until the switch is turned off again.
- **Reset manually:** call `media_time_guard.reset_person`.

## 6. Known limitation

Counting is based on the `playing` state. **Muted or very quiet playback still counts**,
because the player is still "playing".

## 7. Who may change it?

With the restriction switched on in the **Access** step, only **admins**, the **selected users** and
**automations** may change this person's media time (extend, extra minutes, suspend today,
block/unblock, reset). Everyone else – e.g. the account of a wall tablet the kids use – gets
"Unauthorized", whether via dashboard, Assist or API. The remaining time stays visible to everyone.

Important: automations run without a user and are therefore always allowed. Don't build an automation
a child can trigger (e.g. via a helper or button) that then extends time. Don't expose the entities to
voice satellites or HomeKit.
