"""Stopping, warning and storage with real media player entities."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from homeassistant.components.media_player import (
    MediaPlayerEntity,
    MediaPlayerEntityFeature as Feature,
    MediaPlayerState,
)
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    async_fire_time_changed,
    setup_test_component_platform,
)

from custom_components.media_time_guard.const import (
    CONF_WARNING_MEDIA_ID,
    CONF_WARNING_METHOD,
    DOMAIN,
    WARNING_METHOD_MEDIA,
)

from .conftest import setup_person


class FakePlayer(MediaPlayerEntity):
    """Player that supports exactly the given features."""

    _attr_should_poll = False

    def __init__(self, name: str, features: Feature) -> None:
        self._attr_name = name
        self._attr_unique_id = name
        self._attr_supported_features = features
        self._attr_state = MediaPlayerState.PLAYING
        self.calls: list = []

    async def _done(self, call, state) -> None:
        self.calls.append(call)
        self._attr_state = state
        self.async_write_ha_state()

    async def async_media_stop(self) -> None:
        await self._done("stop", MediaPlayerState.IDLE)

    async def async_media_pause(self) -> None:
        await self._done("pause", MediaPlayerState.PAUSED)

    async def async_turn_off(self) -> None:
        await self._done("off", MediaPlayerState.OFF)

    async def async_play_media(self, media_type, media_id, **kwargs) -> None:
        self.calls.append(("play", media_id, kwargs.get("announce")))


async def add_players(hass, **features: Feature) -> dict[str, FakePlayer]:
    players = {name: FakePlayer(name, value) for name, value in features.items()}
    setup_test_component_platform(hass, "media_player", list(players.values()))
    assert await async_setup_component(hass, "media_player", {"media_player": {"platform": "test"}})
    await hass.async_block_till_done()
    return players


def ids(players) -> list[str]:
    return [player.entity_id for player in players.values()]


async def test_every_player_is_silenced(hass):
    """A player without STOP must not keep the others playing."""
    players = await add_players(
        hass, stop=Feature.STOP, pause=Feature.PAUSE, off=Feature.TURN_OFF, both=Feature(5)
    )
    players["both"]._attr_supported_features = Feature.STOP | Feature.PAUSE
    players["both"].async_write_ha_state()
    await setup_person(hass, players=ids(players), budget_minutes=0)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert {name: player.calls for name, player in players.items()} == {
        "stop": ["stop"],
        "pause": ["pause"],
        "off": ["off"],
        "both": ["stop"],
    }


async def test_player_without_any_stop_action(hass):
    """It is reported, does not affect others, and the report clears itself."""
    players = await add_players(hass, stop=Feature.STOP, none=Feature.PLAY)
    entry = await setup_person(hass, players=ids(players), budget_minutes=0)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert players["stop"].calls == ["stop"]
    assert players["none"].calls == []
    issue_id = f"unstoppable_players_{entry.entry_id}"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue.translation_placeholders["entities"] == "media_player.none"

    players["none"]._attr_supported_features = Feature.PAUSE
    players["none"].async_write_ha_state()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert set(players["none"].calls) == {"pause"}
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


@pytest.mark.parametrize(
    ("media_id", "expected"),
    [("media-source://media_source/local/gong.mp3", True), ("spotify:track:1", None)],
)
async def test_warning_sound_does_not_replace_the_audiobook(hass, media_id, expected):
    """Sound files are announced where supported; everything else plays as before."""
    players = await add_players(
        hass,
        announce=Feature.STOP | Feature.PLAY_MEDIA | Feature.MEDIA_ANNOUNCE,
        plain=Feature.STOP | Feature.PLAY_MEDIA,
    )
    await setup_person(
        hass,
        players=ids(players),
        budget_minutes=4,
        warning=True,
        options={CONF_WARNING_METHOD: WARNING_METHOD_MEDIA, CONF_WARNING_MEDIA_ID: media_id},
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert players["announce"].calls == [("play", media_id, expected)]
    assert players["plain"].calls == [("play", media_id, None)]


async def test_idle_poll_does_not_write_to_disk(hass):
    entry = await setup_person(hass)
    guard = entry.runtime_data
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=2))
    await hass.async_block_till_done()
    with patch.object(guard._store, "async_delay_save") as save:
        await guard.async_refresh()
        await guard.async_refresh()
        assert not save.called
        guard._extra_minutes = 5
        await guard.async_refresh()
        assert save.call_count == 1


async def test_stored_state_is_deleted_with_the_person(hass, hass_storage):
    entry = await setup_person(hass)
    guard = entry.runtime_data
    await guard._store.async_save(guard._build_storage_data())
    key = guard._store.key
    assert key in hass_storage
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert key not in hass_storage


async def test_used_and_status_sensors(hass):
    players = await add_players(hass, stop=Feature.STOP)
    player = players["stop"]
    entry = await setup_person(hass, name="Test Kid", players=ids(players))
    guard = entry.runtime_data

    def status() -> str:
        return hass.states.get("sensor.media_time_test_kid_status").state

    assert status() == "playing"
    used = hass.states.get("sensor.media_time_test_kid_used")
    assert used.attributes["state_class"] == "total_increasing"
    assert used.attributes["unit_of_measurement"] == "min"

    player._attr_state = MediaPlayerState.IDLE
    player.async_write_ha_state()
    await hass.async_block_till_done()
    assert status() == "available"

    guard._accumulated_seconds = 3600
    await guard.async_refresh()
    await hass.async_block_till_done()
    assert status() == "used_up"
    assert float(hass.states.get("sensor.media_time_test_kid_used").state) == 60

    for entity, expected in (("suspend_today", "suspended"), ("blocked", "blocked")):
        await hass.services.async_call(
            "switch",
            "turn_on",
            {"entity_id": f"switch.media_time_test_kid_{entity}"},
            blocking=True,
        )
        assert status() == expected
