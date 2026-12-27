"""A server with a receiver of its own offers "Use my receiver" on every profile. The public site never does. Written for 9.1.0."""
from __future__ import annotations

import asyncio
import time

import pytest

from app.aircraft.providers import ProviderManager
from app.config import settings
from app.v7 import user_routes
from app.v7.profile_rules import coerce_profile_rules, validate_profile_rules
from app.worker import lookout as lookout_module, monitor
from app.worker.lookout import Lookout
from app.worker.sky import Sky


@pytest.fixture
def manager(monkeypatch):
    found = ProviderManager()
    monkeypatch.setattr(monitor, "_provider_manager", found)
    return found


@pytest.mark.parametrize("mode, url, offered", [("lan_only", "http://receiver.local", True), ("lan_plus_cloud", "http://receiver.local", True),
                                                ("hosted", "http://receiver.local", False), ("lan_only", "", False)])
async def test_only_a_home_server_with_a_receiver_offers_it(manager, monkeypatch, mode, url, offered):
    async def stored(_key, _default=None):
        return mode

    monkeypatch.setattr(settings, "v7_exposure_mode", mode)
    monkeypatch.setattr(settings, "local_adsb_url", url)
    monkeypatch.setattr(user_routes.v7_db, "aget_setting", stored)
    found = await user_routes._own_receiver()
    assert (found is not None) == offered
    if offered:
        assert found == {"heard": False}
        manager.local.last_success_time = time.time() - 5.0
        assert await user_routes._own_receiver() == {"heard": True}
        manager.local.last_success_time = time.time() - 61.0
        assert await user_routes._own_receiver() == {"heard": False}


def test_the_choice_is_kept_and_on_unless_switched_off():
    assert "use_receiver" not in coerce_profile_rules({}) and "use_receiver" not in coerce_profile_rules({"use_receiver": True})
    assert coerce_profile_rules({"use_receiver": False})["use_receiver"] is False
    with pytest.raises(ValueError):
        validate_profile_rules({"use_receiver": "no"})


@pytest.mark.parametrize("choices, asked", [([True], True), ([None], True), ([False], False), ([False, True], True)])
def test_the_receiver_is_read_while_anybody_wants_it(manager, monkeypatch, choices, asked):
    questions = []

    async def rows(*_a):
        questions.append(1)
        return []

    monkeypatch.setattr(settings, "local_adsb_url", "http://receiver.local")
    monkeypatch.setattr(manager.local, "get_aircraft_in_area", rows)
    monkeypatch.setattr(lookout_module, "LOCAL_RECEIVER_S", 0.0)
    lookout = Lookout(Sky())
    lookout.watch([{"user_id": n + 1, "location": {"latitude": 10.0, "longitude": 20.0, "radius_km": 10.0},
                    "preferences": {} if choice is None else {"use_receiver": choice}} for n, choice in enumerate(choices)])
    asyncio.run(lookout._listen_locally())
    assert bool(questions) == asked
