import asyncio
import logging
import threading

import ha_rig
import pytest
from ha_rig import (
    B_ONLY,
    PROFILE,
    PROFILES,
    STATIONS,
    Harness,
    drive,
    profiles_path,
    rebound,
    setup_tcc,
    tick,
    write_profiles,
)
from runtime_rig import bump_mtime

from custom_components.train_commute_companion.const import REFRESH_S
from custom_components.train_commute_companion.location import place_zones
from train_commute_companion.location import LocationKind
from train_commute_companion.providers.base import ProviderError
from train_commute_companion.runtime import Runtime

pytestmark = pytest.mark.usefixtures("tcc_freezer")

VIA_UT = (PROFILES / "located_via_ut.yaml").read_text()
DIRECT = (PROFILES / "located_direct.yaml").read_text()
RADIUS_300 = (PROFILES / "located_300.yaml").read_text()
OTHER = (PROFILES / "located_via_ut_other.yaml").read_text()
TELEGRAM = (PROFILES / "located_via_ut_telegram.yaml").read_text()
OFF = (PROFILES / "located_via_ut_off.yaml").read_text()
MIXED = (PROFILES / "located_via_ut_mixed.yaml").read_text()
POSITIONS = {"AAA": (52.0, 5.0), "UT": (52.1, 5.1)}
HOME = (52.01, 5.01)
FAR = (52.5, 5.5)
PERSON = "person.someone"
HOST_LOGGER = "custom_components.train_commute_companion.host"


def set_person(hass, lat, lon, **extra):
    set_home_zone(hass)
    hass.states.async_set(PERSON, "not_home", {"latitude": lat, "longitude": lon, **extra})


def set_person_state(hass, state, coords=None, **extra):
    set_home_zone(hass)
    attrs = {} if coords is None else {"latitude": coords[0], "longitude": coords[1]}
    hass.states.async_set(PERSON, state, {**attrs, **extra})


def set_home_zone(hass):
    hass.states.async_set("zone.home", "0", {"latitude": 52.01, "longitude": 5.01, "radius": 100})


def spy_on_location(rt: Runtime, calls: list[tuple[str | None, LocationKind]]) -> None:
    orig = rt.report_location

    async def spy(profile_id, event, *rest, **kw):
        calls.append((event.zone, event.kind))
        return await orig(profile_id, event, *rest, **kw)

    rt.report_location = spy


async def start_tracker(h: Harness) -> None:
    """Seeds from the person state now: the tracker restarts, and a spy records what it sends."""
    await h.hass.async_block_till_done()  # events of the setup are not under test
    h.calls = calls = []
    h.provider.positions = dict(POSITIONS)
    await h.entry.runtime_data.coordinator.async_refresh()

    await h.host.run(lambda rt: spy_on_location(rt, calls))
    tracker = h.entry.runtime_data.tracker
    await tracker.stop()
    tracker.start()
    await h.hass.async_block_till_done()


async def spied(h):
    await h.hass.async_block_till_done()
    return h.calls


def texts(h):
    return [c.data["message"] for c in h.pushes]


def loud(call) -> bool:
    return call.data["data"]["push"]["interruption-level"] == "time-sensitive"


async def test_leaving_home_sends_leave_event(hass):
    h = await setup_tcc(hass, VIA_UT)
    set_person(hass, *HOME)
    await start_tracker(h)
    set_person(hass, 52.05, 5.05)
    assert await spied(h) == [("home", "leave")]


async def test_station_zone_report_after_departure_is_missed_first_train(hass):  # 10.4, Q12
    h = await setup_tcc(hass, VIA_UT, now="08:00")
    await start_tracker(h)
    await drive(h, "08:18")
    set_person(hass, 52.0, 5.0)  # in AAA's station zone, after the 08:12 left
    await drive(h, "08:20")
    assert await spied(h) == [("AAA", "enter")]
    assert not any("missed" in t.lower() for t in texts(h)), texts(h)  # only suspect
    await drive(h, "08:26")  # the tracker still sits there 12 min after the departure
    assert await spied(h) == [("AAA", "enter"), ("AAA", "still")]
    assert any("missed" in c.data["message"].lower().lower() and loud(c) for c in h.pushes), texts(
        h
    )


async def test_station_list_down_at_restart_recovers_station_zones(hass):  # 8, 7.11
    h = await setup_tcc(hass, VIA_UT, now="08:00")
    down = True

    async def stations():  # as the NS provider: positions come with the station list
        if down:
            raise ProviderError("station endpoint down")
        h.provider.positions = dict(POSITIONS)
        return STATIONS

    h.provider.stations = stations
    assert await hass.config_entries.async_reload(h.entry.entry_id)
    h = await rebound(h)  # the stored config runs; the station list failed
    await start_tracker(h)
    h.provider.positions = {}
    await h.entry.runtime_data.coordinator.async_refresh()
    set_person(hass, 52.0, 5.0)  # at AAA, but no station zone exists yet
    set_person(hass, *FAR)
    assert await spied(h) == []
    down = False
    await drive(h, "08:02")
    await h.host.run(
        lambda rt: rt.reload_if_changed()
    )  # the 10 s file watch, with the file unchanged
    await h.entry.runtime_data.coordinator.async_refresh()  # the view carries the new positions
    set_person(hass, 52.0, 5.0)
    assert await spied(h) == [("AAA", "enter")]


async def test_starting_inside_a_zone_sends_nothing(hass):
    h = await setup_tcc(hass, VIA_UT)
    set_person(hass, *HOME)
    await start_tracker(h)
    assert await spied(h) == []


async def test_unavailable_or_no_coordinates_sends_nothing(hass):  # Review Focus 3
    h = await setup_tcc(hass, VIA_UT)
    set_person(hass, *HOME)
    await start_tracker(h)
    set_person_state(hass, "unavailable")
    set_person_state(hass, "not_home", coords=None)
    set_person_state(hass, "unknown")
    assert await spied(h) == []


async def test_home_then_no_coordinates_sends_no_leave(hass):
    h = await setup_tcc(hass, VIA_UT)
    set_home_zone(hass)
    set_person_state(hass, "home", coords=HOME)
    await start_tracker(h)
    set_person_state(hass, "not_home", coords=None)  # a router tracker
    assert await spied(h) == []


async def test_updates_inside_one_zone_send_one_report_per_2_min(hass):
    h = await setup_tcc(hass, VIA_UT)
    set_person(hass, 52.1, 5.1)
    await start_tracker(h)
    for i in range(1, 11):
        ha_rig.FREEZER.tick(5)
        set_person(hass, 52.1 + i * 1e-5, 5.1)
    assert await spied(h) == []  # the seed started the report timer
    ha_rig.FREEZER.tick(120)
    set_person(hass, 52.1 + 11e-5, 5.1)
    assert await spied(h) == [("UT", "report")]
    ha_rig.FREEZER.tick(60)
    set_person(hass, 52.1 + 12e-5, 5.1)
    assert await spied(h) == [("UT", "report")]
    ha_rig.FREEZER.tick(60)
    set_person(hass, 52.1 + 13e-5, 5.1)
    assert await spied(h) == [("UT", "report")] * 2


async def test_an_enter_starts_the_report_timer(hass):
    h = await setup_tcc(hass, VIA_UT)
    set_person(hass, *FAR)
    await start_tracker(h)
    set_person(hass, 52.1, 5.1)
    ha_rig.FREEZER.tick(5)
    set_person(hass, 52.10001, 5.1)
    assert await spied(h) == [("UT", "enter")]
    ha_rig.FREEZER.tick(120)
    set_person(hass, 52.10002, 5.1)
    assert await spied(h) == [("UT", "enter"), ("UT", "report")]


async def test_a_fix_inside_the_report_timer_is_dropped_not_deferred(hass):
    h = await setup_tcc(hass, VIA_UT, now="08:00")
    await start_tracker(h)
    await drive(h, "08:11")
    set_person(hass, 52.0, 5.0)  # in AAA's station zone, before the 08:12 leaves
    assert await spied(h) == [("AAA", "enter")]
    ha_rig.FREEZER.tick(90)  # after the departure, inside the timer the enter started
    set_person(hass, 52.00001, 5.0)
    set_person(hass, 52.00001, 5.0, battery_level=50)  # a still phone: no new fix
    await drive(h, "08:18")
    assert await spied(h) == [("AAA", "enter")]
    assert not any("missed" in c.data["message"].lower().lower() for c in h.pushes), texts(h)
    set_person(hass, 52.00002, 5.0)  # only the next moved fix reports
    await drive(h, "08:20")
    assert await spied(h) == [("AAA", "enter"), ("AAA", "report")]
    await drive(h, "08:26")  # Q12: the vouch 12 min after the departure confirms the miss
    assert await spied(h) == [("AAA", "enter"), ("AAA", "report"), ("AAA", "still")]
    assert any("missed" in c.data["message"].lower().lower() and loud(c) for c in h.pushes), texts(
        h
    )


async def test_a_failed_enter_starts_no_report_timer(hass):
    h = await setup_tcc(hass, VIA_UT)
    set_person(hass, *FAR)
    await start_tracker(h)
    host = h.entry.runtime_data.host
    spy = await host.run(lambda rt: rt.report_location)

    async def broken(*args, **kwargs):
        raise RuntimeError("inner failure")

    await host.run(lambda rt: setattr(rt, "report_location", broken))
    set_person(hass, 52.1, 5.1)
    await hass.async_block_till_done()
    await host.run(lambda rt: setattr(rt, "report_location", spy))
    ha_rig.FREEZER.tick(5)
    set_person(hass, 52.10001, 5.1)
    assert await spied(h) == [("UT", "report")]  # the core hears the user is here after all


async def test_an_enter_ns_did_not_answer_starts_no_report_timer(hass):
    h = await setup_tcc(hass, VIA_UT, now="08:00")
    set_person(hass, *FAR)
    await start_tracker(h)
    await drive(h, "08:15")  # 3 min after the 08:12 left
    answering = h.provider.trips

    async def timing_out(q):
        raise TimeoutError

    h.provider.trips = timing_out
    set_person(hass, 52.0, 5.0)  # in AAA's zone
    assert await spied(h) == [("AAA", "enter")]
    h.provider.trips = answering
    ha_rig.FREEZER.tick(30)
    set_person(hass, 52.00001, 5.0)  # inside the 2 minutes, and it still reports
    await drive(h, "08:16")
    assert await spied(h) == [("AAA", "enter"), ("AAA", "report")]


async def test_waiting_at_the_station_gets_no_left_note(hass):  # Q4
    h = await setup_tcc(hass, VIA_UT, now="08:00")
    set_person(hass, *FAR)
    await start_tracker(h)
    await drive(h, "08:05")
    set_person(hass, 52.0, 5.0)  # in AAA's zone before the 08:12
    await drive(h, "08:14")
    assert await spied(h) == [("AAA", "enter")]
    assert not any("has left" in t for t in texts(h)), texts(h)


async def test_no_location_keeps_the_left_note(hass):  # Q4: no evidence, the hedge stays
    h = await setup_tcc(hass, VIA_UT, now="08:00")
    set_person(hass, *FAR)
    await start_tracker(h)
    await drive(h, "08:14")
    assert any("has left" in t for t in texts(h)), texts(h)
    assert await spied(h) == []  # away from home: nothing to vouch for (Q10)


async def test_home_vouches_before_and_twelve_minutes_after_departure(hass):  # Q3, Q10, Q12
    h = await setup_tcc(hass, VIA_UT, now="08:00")
    set_person(hass, *HOME)  # at rest at home: the phone sends no fixes
    await start_tracker(h)
    await drive(h, "08:04")
    assert [t for t in texts(h) if "Leave now" in t] == ["Office A: Leave now for the 08:12 train."]
    assert await spied(h) == []
    await drive(h, "08:10")
    assert await spied(h) == [("home", "still")]  # 5 min before the 08:12
    await drive(h, "08:16")
    assert await spied(h) == [("home", "still")]  # once per train and stage
    assert not any("missed" in t.lower() for t in texts(h)), texts(
        h
    )  # presence is no proof (rule 6)
    assert any("has left" in t for t in texts(h)), texts(h)  # the silent hedge (rule 5)
    await drive(h, "08:30")
    assert await spied(h) == [("home", "still")] * 2  # the 08:24 vouch, once
    missed = [c for c in h.pushes if "missed" in c.data["message"].lower()]
    assert [c.data["message"] for c in missed] == [
        "Office A: Missed 08:12\nNext train 08:44\nLeave by 08:34\nNS checked just now: runs"
    ]
    assert loud(missed[0])


SIGNALS = VIA_UT + (
    "      wifi: {home: device_tracker.phone_wifi}\n      activity_entity: sensor.phone_activity\n"
)


async def test_home_wifi_at_departure_is_an_immediate_miss(hass):  # Q12 rule 3a
    h = await setup_tcc(hass, SIGNALS, now="08:00")
    set_person(hass, *HOME)
    hass.states.async_set("device_tracker.phone_wifi", "home", {"essid": "example"})
    await start_tracker(h)
    await drive(h, "08:14")
    assert await spied(h) == [("home", "still")] * 2  # before, then at the departure with Wi-Fi
    missed = [c for c in h.pushes if "missed" in c.data["message"].lower()]
    assert [c.data["message"] for c in missed] == [
        "Office A: Missed 08:12\nNext train 08:44\nLeave by 08:34\nNS checked just now: runs"
    ]
    assert loud(missed[0])


async def test_home_wifi_lost_means_an_old_home_position_is_no_miss(hass):
    # 2026-12-15: the phone app slept from home to the office and each train was told as missed
    h = await setup_tcc(hass, SIGNALS, now="08:00")
    set_person(hass, *HOME)
    hass.states.async_set("device_tracker.phone_wifi", "home")
    await start_tracker(h)
    await drive(h, "08:04")
    hass.states.async_set("device_tracker.phone_wifi", "not_home")  # left, with no new position
    await drive(h, "08:30")
    assert await spied(h) == []  # the old position vouches for nothing
    assert any("has left" in t for t in texts(h)), texts(h)  # the silent hedge stays
    assert not any("missed" in t.lower() for t in texts(h)), texts(h)


async def test_home_wifi_lost_while_a_vouch_waits_stops_it(hass):
    h = await setup_tcc(hass, SIGNALS, now="08:00")
    set_person(hass, *HOME)
    hass.states.async_set("device_tracker.phone_wifi", "home")
    await start_tracker(h)
    await drive(h, "08:06")
    data = h.entry.runtime_data
    async with data.tracker._locks["p1"]:  # an earlier fix is still being handled
        h.clock.jump(2)
        ha_rig.FREEZER.tick(120)
        await data.coordinator.async_refresh()  # 08:08: the vouch before the 08:12 is queued
        assert data.tracker._still_sent["p1"]
        hass.states.async_set("device_tracker.phone_wifi", "not_home")
    assert await spied(h) == []


@pytest.mark.parametrize(
    ("activity", "attrs", "proves_miss"),
    [
        ("Stationary", {}, True),
        ("Stationary", {"confidence": "Low"}, False),
        ("Stationary", {"Confidence": "Low", "Types": ["Stationary"]}, False),
        ("Stationary", {"types": ["Stationary", "Automotive"]}, False),
        ("Stationary", {"Confidence": "High", "Types": ["Stationary", "Automotive"]}, False),
        ("still", {"still": 80, "in_vehicle": 10}, True),
        ("still", {"still": 42}, False),
        ("still", {"still": 80, "in_vehicle": 70}, False),
    ],
)
async def test_resting_phone_at_the_station_is_missed_three_minutes_after(
    hass, activity, attrs, proves_miss
):
    h = await setup_tcc(hass, SIGNALS, now="08:00")
    set_person(hass, *FAR)
    await start_tracker(h)
    await drive(h, "08:05")
    set_person(hass, 52.0, 5.0)  # waits at AAA for the 08:12
    await drive(h, "08:14")
    hass.states.async_set("sensor.phone_activity", activity, attrs)  # reported after it left
    await drive(h, "08:15")
    set_person(hass, 52.00001, 5.0)
    await drive(h, "08:16")
    assert await spied(h) == [("AAA", "enter"), ("AAA", "report")]
    assert (
        any("missed" in c.data["message"].lower() and loud(c) for c in h.pushes) == proves_miss
    ), texts(h)


async def test_fast_fix_after_departure_keeps_the_train(hass):  # Q12 rule 2
    h = await setup_tcc(hass, VIA_UT, now="08:00")
    set_person(hass, *FAR)
    await start_tracker(h)
    await drive(h, "08:05")
    set_person(hass, 52.0, 5.0)  # waits at AAA for the 08:12
    await drive(h, "08:14")
    # a person's speed comes from its source tracker, in m/s
    hass.states.async_set("device_tracker.phone", "not_home", {"speed": 12})
    set_person(hass, 52.00001, 5.0, source="device_tracker.phone")  # pulling out, still in zone
    await drive(h, "08:30")
    assert await spied(h) == [("AAA", "enter"), ("AAA", "report"), ("AAA", "still")]
    assert not any("missed" in t.lower() for t in texts(h)), texts(h)


async def test_station_confirm_vouch_judged_without_ns_is_sent_again(hass):  # Q12 rule 4
    h = await setup_tcc(hass, VIA_UT, now="08:00")
    set_person(hass, *FAR)
    await start_tracker(h)
    await drive(h, "08:05")
    set_person(hass, 52.0, 5.0)  # waits at AAA; the 08:12 leaves without the user
    await drive(h, "08:23:30")
    h.provider.error = lambda q: ProviderError("down")
    await drive(h, "08:24")  # the +12 vouch meets an NS failure
    assert not any("missed" in t.lower() for t in texts(h)), texts(h)
    h.provider.error = lambda q: None
    await drive(h, "08:26")  # owed again while its stage lasts, and now answered
    assert (await spied(h))[:2] == [("AAA", "enter"), ("AAA", "still")]
    assert set((await spied(h))[2:]) == {("AAA", "still")}
    assert any("missed" in c.data["message"].lower() and loud(c) for c in h.pushes), texts(h)


async def test_activity_restamped_by_a_start_is_not_fresh(hass):  # Q12 3b
    # HA stamps a restored state with its start time: a "Stationary" from waiting on the
    # platform before the restart would look fresh after the departure
    h = await setup_tcc(hass, SIGNALS, now="08:13")
    hass.states.async_set("sensor.phone_activity", "Stationary")
    set_person(hass, 52.0, 5.0)
    await start_tracker(h)
    await drive(h, "08:15:30")
    set_person(hass, 52.00001, 5.0)  # a lagging station fix while the user rides
    await drive(h, "08:16")
    assert await spied(h) == [("AAA", "report")]
    assert not any("missed" in t.lower() for t in texts(h)), texts(h)


async def test_coarse_fix_clear_of_every_zone_is_a_leave(hass):  # Q12 rule 2
    h = await setup_tcc(hass, VIA_UT)
    set_person(hass, 52.1, 5.1)  # at UT
    await start_tracker(h)
    set_person(hass, *FAR, gps_accuracy=2000)  # cell-level, but kilometres from any zone
    assert await spied(h) == [("UT", "leave")]


async def test_no_still_when_the_tracker_is_unavailable(hass):  # Q10
    h = await setup_tcc(hass, VIA_UT, now="08:00")
    set_person(hass, *HOME)
    await start_tracker(h)
    set_person_state(hass, "unavailable")
    await drive(h, "08:14")
    assert await spied(h) == []


async def test_attribute_change_with_old_coordinates_sends_nothing(hass):
    h = await setup_tcc(hass, VIA_UT, now="08:00")
    set_person(hass, 52.0, 5.0)  # in AAA's zone before the train
    await start_tracker(h)
    await drive(h, "08:18")
    set_person(hass, 52.0, 5.0, battery_level=40)  # last_updated moves, the fix does not
    await drive(h, "08:20")
    assert await spied(h) == []
    assert not any("missed" in t.lower() for t in texts(h)), texts(h)


async def test_running_old_route_and_removed_profile_keep_tracking(hass):
    h = await setup_tcc(hass, VIA_UT, now="07:50")
    await start_tracker(h)
    set_person(hass, *FAR)
    await drive(h, "08:00")
    write_profiles(hass, DIRECT)  # UT is no longer a transfer, but the occurrence rides via it
    await h.host.run(lambda rt: rt.reload_if_changed())
    await h.entry.runtime_data.coordinator.async_refresh()
    set_person(hass, 52.1, 5.1)
    assert await spied(h) == [("UT", "enter")]
    write_profiles(hass, B_ONLY)  # p1 is removed but still runs
    await h.host.run(lambda rt: rt.reload_if_changed())
    await h.entry.runtime_data.coordinator.async_refresh()
    assert "p1" not in {
        p.id for p in h.entry.runtime_data.coordinator.data.profiles if p.id != "p1"
    }
    set_person(hass, *FAR)
    assert await spied(h) == [("UT", "enter"), ("UT", "leave")]


async def test_station_radius_comes_from_profile(hass):
    h = await setup_tcc(hass, RADIUS_300)
    set_person(hass, *FAR)
    await start_tracker(h)
    set_person(hass, 52.1018, 5.1)  # about 200 m from UT
    assert await spied(h) == [("UT", "enter")]


async def test_fix_less_accurate_than_the_station_radius_is_ignored(hass):  # 8, rule 6
    h = await setup_tcc(hass, VIA_UT)
    set_person(hass, *FAR)
    await start_tracker(h)
    set_person(hass, 52.1, 5.1, gps_accuracy=4000)  # centred on UT, but anywhere for kilometres
    assert await spied(h) == []
    set_person(hass, 52.1, 5.1, gps_accuracy=20)  # the same point, now accurate
    assert await spied(h) == [("UT", "enter")]


async def test_fix_with_a_malformed_accuracy_is_not_trusted(hass):
    h = await setup_tcc(hass, VIA_UT)
    set_person(hass, *FAR)
    await start_tracker(h)
    set_person(hass, 52.1, 5.1, gps_accuracy="20")
    assert await spied(h) == []
    set_person(hass, 52.1, 5.1, gps_accuracy=None)  # a null is "accuracy unknown"
    assert await spied(h) == [("UT", "enter")]


async def test_place_zones_name_places_by_role_and_skip_missing_entities(hass):
    h = await setup_tcc(hass, VIA_UT)
    loc = h.entry.runtime_data.coordinator.data.profiles[0].location
    assert place_zones(hass, loc) == []  # no zone.home yet, no work entity
    set_home_zone(hass)
    assert {z.name: z.radius_m for z in place_zones(hass, loc)} == {"home": 100}


async def test_profile_without_location_is_not_tracked(hass):
    h = await setup_tcc(hass, PROFILE)
    await start_tracker(h)
    set_person(hass, *FAR)
    set_person(hass, 52.1, 5.1)
    assert await spied(h) == []


async def test_unload_with_a_location_event_in_flight_is_clean(hass, caplog):
    h = await setup_tcc(hass, VIA_UT)
    set_person(hass, *FAR)
    await start_tracker(h)
    set_person(hass, 52.1, 5.1)
    assert await hass.config_entries.async_unload(h.entry.entry_id)
    await hass.async_block_till_done()
    # the host's own 10 s join error under the frozen test clock is not about location
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR and r.name != HOST_LOGGER]
    assert not errors, errors
    assert not any(t.name == "tcc-runtime" for t in threading.enumerate())


async def reload_profiles(h, text):
    write_profiles(h.hass, text)
    await h.host.run(lambda rt: rt.reload_if_changed())
    await h.entry.runtime_data.coordinator.async_refresh()


@pytest.mark.parametrize("text", [TELEGRAM, OFF, OTHER], ids=["telegram", "disabled", "replaced"])
async def test_source_change_during_pending_work_drops_it(hass, text):
    h = await setup_tcc(hass, VIA_UT)
    set_person(hass, *FAR)
    await start_tracker(h)
    pid = h.entry.runtime_data.coordinator.data.profiles[0].id
    async with h.entry.runtime_data.tracker._locks.setdefault(pid, asyncio.Lock()):
        set_person(hass, 52.1, 5.1)  # the old source enters UT while this fix waits for the lock
        await asyncio.sleep(0)
        await reload_profiles(h, text)
    assert await spied(h) == []


@pytest.mark.parametrize("text", [TELEGRAM, OFF, OTHER], ids=["telegram", "disabled", "replaced"])
async def test_source_change_during_a_send_drops_the_rest_of_the_fix(hass, text, monkeypatch):
    h = await setup_tcc(hass, VIA_UT)
    set_person(hass, *HOME)
    await start_tracker(h)
    hit, release = hold_trips(h, monkeypatch)
    set_person(hass, 52.1, 5.1)  # a leave of home, held in its NS request, then an enter of UT
    assert await hass.async_add_executor_job(hit.wait, 30)
    await reload_profiles(h, text)
    await h.host.run(lambda rt: release.set())
    assert await spied(h) == [("home", "leave")]


def evidence(rt: Runtime) -> list[str]:
    return [z for s in rt.state.occurrences.values() for z in s.zone_reports]


@pytest.mark.parametrize("text", [TELEGRAM, OFF, OTHER], ids=["telegram", "disabled", "replaced"])
async def test_source_change_during_runtime_request_writes_no_evidence(hass, text, monkeypatch):
    h = await setup_tcc(hass, VIA_UT)
    set_person(hass, *FAR)
    await start_tracker(h)
    hit, release = threading.Event(), asyncio.Event()  # release lives on the runtime loop
    real = h.provider.trips

    async def held(q):
        if not hit.is_set():  # only the location event's request; a reload may ask too
            hit.set()
            await release.wait()
        return await real(q)

    monkeypatch.setattr(h.provider, "trips", held)
    set_person(hass, 52.1, 5.1)  # event dispatched, the core's NS request waits
    assert await hass.async_add_executor_job(hit.wait, 30)
    await reload_profiles(h, text)
    await h.host.run(lambda rt: release.set())
    assert await spied(h) == [("UT", "enter")]  # dispatched under the old source
    assert await h.host.run(evidence) == []  # and never written


@pytest.mark.parametrize("state", [None, "unavailable", "unknown", "not_home"])
async def test_replaced_tracker_starts_with_no_zone(hass, state):
    h = await setup_tcc(hass, VIA_UT)
    set_person(hass, *HOME)
    await start_tracker(h)  # seeds home for person.someone
    if state is not None:
        hass.states.async_set("person.other", state, {})  # unseedable: no coordinates
    await reload_profiles(h, OTHER)
    await hass.async_block_till_done()
    hass.states.async_set("person.other", "not_home", {"latitude": FAR[0], "longitude": FAR[1]})
    assert await spied(h) == []  # no leave of a home the new tracker was never seen in


async def test_mixed_case_entity_is_tracked(hass):
    h = await setup_tcc(hass, MIXED)
    set_person(hass, *FAR)
    await start_tracker(h)
    set_person(hass, 52.1, 5.1)
    assert await spied(h) == [("UT", "enter")]


async def switch_away_and_back(h) -> None:
    """TELEGRAM then VIA_UT again, both read by the runtime before the coordinator refreshes
    once: the tracker never sees the telegram source, only a new epoch."""
    for text in (TELEGRAM, VIA_UT):
        write_profiles(h.hass, text)
        bump_mtime(profiles_path(h.hass))
        await h.host.run(lambda rt: rt.reload_if_changed())
    await h.entry.runtime_data.coordinator.async_refresh()


def hold_trips(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> tuple[threading.Event, asyncio.Event]:
    """The first NS request waits on `release` (set on the runtime loop); `hit` marks it."""
    hit, release = threading.Event(), asyncio.Event()
    real = h.provider.trips

    async def held(q):
        if not hit.is_set():  # only the location event's request; a reload may ask too
            hit.set()
            await release.wait()
        return await real(q)

    monkeypatch.setattr(h.provider, "trips", held)
    return hit, release


async def test_source_restored_during_runtime_request_writes_no_evidence(hass, monkeypatch):
    h = await setup_tcc(hass, VIA_UT)
    set_person(hass, *FAR)
    await start_tracker(h)
    hit, release = hold_trips(h, monkeypatch)
    set_person(hass, 52.1, 5.1)
    assert await hass.async_add_executor_job(hit.wait, 30)
    await reload_profiles(h, TELEGRAM)
    await reload_profiles(h, VIA_UT)  # the same settings as when the event was read
    await h.host.run(lambda rt: release.set())
    assert await spied(h) == [("UT", "enter")]
    assert await h.host.run(evidence) == []


async def test_events_after_a_source_change_and_refresh_are_written(hass):
    h = await setup_tcc(hass, VIA_UT)
    set_person(hass, *FAR)
    await start_tracker(h)
    await reload_profiles(h, TELEGRAM)
    await reload_profiles(h, VIA_UT)
    await tick(hass, REFRESH_S + 1)
    set_person(hass, 52.5001, 5.5)  # still far: seeded by the re-tracked source
    set_person(hass, 52.1, 5.1)
    assert await spied(h) == [("UT", "enter")]
    assert "UT" in await h.host.run(evidence)  # the new epoch is read, not a cached one


async def test_event_queued_behind_the_lock_across_a_switch_back_is_dropped(hass, monkeypatch):
    h = await setup_tcc(hass, VIA_UT)
    set_person(hass, *FAR)
    await start_tracker(h)
    hit, release = hold_trips(h, monkeypatch)
    set_person(hass, 52.1, 5.1)  # held in the runtime request, under the profile lock
    assert await hass.async_add_executor_job(hit.wait, 30)
    set_person(hass, 52.0, 5.0)  # queues behind the lock with the old epoch
    await switch_away_and_back(h)
    refreshed = asyncio.Event()
    unsubscribe = h.entry.runtime_data.coordinator.async_add_listener(refreshed.set)
    refresh = hass.async_create_task(tick(hass, REFRESH_S + 1))
    try:
        # tick also drains the deliberately blocked location tasks, so release after the refresh.
        async with asyncio.timeout(5):
            await refreshed.wait()
    finally:
        unsubscribe()
        await h.host.run(lambda rt: release.set())
        await refresh
    await spied(h)
    assert await h.host.run(evidence) == []  # the queued event kept its old epoch


async def test_zone_radius_edit_reseeds(hass):
    h = await setup_tcc(hass, VIA_UT)
    set_person(hass, 52.1018, 5.1)  # about 200 m from UT: outside its 150 m circle
    await start_tracker(h)
    await reload_profiles(h, RADIUS_300)  # the same entity, a wider circle: a new epoch
    await hass.async_block_till_done()
    set_person(hass, 52.1019, 5.1)  # inside the new circle, no move across it
    calls = await spied(h)
    assert not [c for c in calls if c[1] in ("enter", "leave")], calls


async def test_a_runtime_error_from_the_core_is_logged_not_taken_for_a_stopped_runtime(
    hass, caplog
):
    h = await setup_tcc(hass, VIA_UT)
    set_person(hass, *HOME)
    await start_tracker(h)

    async def broken(*args, **kwargs):
        raise RuntimeError("inner failure")

    await h.entry.runtime_data.host.run(lambda rt: setattr(rt, "report_location", broken))
    set_person(hass, 52.05, 5.05)
    await hass.async_block_till_done()
    assert "location event for" in caplog.text


async def test_stopped_location_owner_ignores_queued_sync(hass):
    h = await setup_tcc(hass, VIA_UT)
    set_person(hass, *HOME)
    await start_tracker(h)
    tracker = h.entry.runtime_data.tracker
    await tracker.stop()
    tracker._sync()
    assert tracker._tracked == {}
    assert tracker._unsub_state is None
    assert tracker._unsub_data is None


OT = (52.2, 5.2)  # another station on no route of the profile
NEAR_OT = (52.2036, 5.2)  # about 400 m north of it


def other_world():
    from builders import ONE_TRANSFER, make_connection, make_leg

    return [
        *ONE_TRANSFER,
        make_connection([make_leg("OT", "RTD", "08:20", "09:00", number="9020")]),
    ]


async def at_other_station(hass, **extra):
    h = await setup_tcc(hass, VIA_UT, now="07:50", world=other_world())
    await drive(h, "07:56")  # the window opened: TCC's own guess, not yet confirmed
    set_person(hass, *FAR)
    await start_tracker(h)
    h.provider.positions = {**POSITIONS, "OT": OT}
    await h.entry.runtime_data.coordinator.async_refresh()
    set_person(hass, *NEAR_OT, gps_accuracy=30, **extra)
    await hass.async_block_till_done()
    return h


async def test_a_fix_near_another_station_asks_once_through_the_tracker(hass):
    h = await at_other_station(hass)
    assert await spied(h) == [("OT", "enter")]
    asks = [c for c in h.pushes if "are you taking the 08:20 from OT" in c.data["message"]]
    assert len(asks) == 1
    assert [a["title"] for a in asks[0].data["data"]["actions"]] == ["Yes", "Other train", "No"]
    action = asks[0].data["data"]["actions"][0]["action"]
    hass.bus.async_fire("mobile_app_notification_action", {"action": action})
    await hass.async_block_till_done()
    await h.entry.runtime_data.coordinator.async_refresh()
    lock = hass.states.get("sensor.office_a_outbound_lock")
    assert lock.attributes["source"] == "choose"
    status = hass.states.get("sensor.office_a_outbound_status")
    assert status.attributes["boarding_station"] == "OT"


async def test_driving_past_another_station_asks_nothing_through_the_tracker(hass):
    h = await at_other_station(hass, speed=13.0)
    assert await spied(h) == [("OT", "enter")]
    assert not any("are you taking" in c.data["message"] for c in h.pushes)


async def test_station_fix_carries_whether_it_is_inside_the_station_circle(hass):
    """The core commits a known other station on a first fix only with this proof."""
    h = await setup_tcc(hass, VIA_UT)
    set_person(hass, *FAR)
    await start_tracker(h)
    seen = []

    def spy_evidence(rt: Runtime) -> None:
        orig = rt.report_location

        async def spy(profile_id, event, *rest, **kw):
            seen.append((event.zone, event.kind, event.evidence.in_station))
            return await orig(profile_id, event, *rest, **kw)

        rt.report_location = spy

    await h.host.run(spy_evidence)
    set_person(hass, 52.1, 5.1, gps_accuracy=20)
    await hass.async_block_till_done()
    set_person(hass, *FAR, gps_accuracy=20)
    await hass.async_block_till_done()
    set_person(hass, 52.1, 5.1)  # accuracy unknown: no proof
    await hass.async_block_till_done()
    assert seen == [("UT", "enter", True), ("UT", "leave", False), ("UT", "enter", False)]


async def test_a_vouch_carries_whether_the_fix_is_inside_the_station_circle(hass):  # Q12
    h = await setup_tcc(hass, VIA_UT, now="08:00")
    await start_tracker(h)
    seen = []
    await drive(h, "08:18")
    set_person(hass, 52.0, 5.0, gps_accuracy=10)  # inside AAA's circle, after the 08:12 left
    await drive(h, "08:20")

    async def spy(rt):
        report = rt.report_location

        async def wrapped(profile_id, event, *rest, **kw):
            seen.append((event.kind, event.evidence.in_station))
            return await report(profile_id, event, *rest, **kw)

        rt.report_location = wrapped

    await h.host.run(spy)
    await drive(h, "08:26")
    assert ("still", True) in seen
