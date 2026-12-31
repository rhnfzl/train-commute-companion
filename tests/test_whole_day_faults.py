"""Plays a commute morning and lets one thing go wrong at each moment that matters.

A short fault may delay a message. It must not lose, double, invent or reword one, and it must not
change the statistics. A new message of this morning, or a new switch that changes one, is covered
without a new test."""

from collections import Counter
from dataclasses import fields
from datetime import timedelta

import pytest
from runtime_rig import PROFILE, Rig, at, bump_mtime, make_connection, make_leg

from train_commute_companion.location import LocationEvent
from train_commute_companion.model import AlertSettings
from train_commute_companion.store import StorageError

ONE_PROFILE = PROFILE.split('  - id: "p2"')[0]
STEP = timedelta(minutes=1, milliseconds=1)  # an alert's id holds its time: no two are alike
NEWS = 13  # the tick, after the message that all is well, at which NS changes the train
SWITCHES = [f.name for f in fields(AlertSettings) if f.default is True]


def world(late: int | str) -> list:
    if late == "cancelled":  # the usual train; there is a later one
        return [
            make_connection(
                [
                    make_leg("AAA", "UT", "08:12", "08:40", number="1234", cancelled=True),
                    make_leg("UT", "RTD", "08:50", "09:24", number="5678"),
                ]
            ),
            make_connection(
                [
                    make_leg("AAA", "UT", "08:32", "09:00", number="1236"),
                    make_leg("UT", "RTD", "09:10", "09:44", number="5680"),
                ]
            ),
        ]
    return [
        make_connection(
            [
                make_leg("AAA", "UT", "08:12", "08:40", number="1234", delay_dep=late),
                make_leg("UT", "RTD", "08:50", "09:24", number="5678", delay_arr=late),
            ]
        ),
        make_connection([make_leg("RTD", "AAA", "17:52", "18:30", number="7952")]),
    ]


def profile(**alerts) -> str:
    rows = "".join(f"      {k}: {str(v).lower()}\n" for k, v in alerts.items())
    return ONE_PROFILE + (f"    alerts:\n{rows}" if alerts else "")


async def morning(tmp_path, *, late=0, phone=False, broken=lambda tick, save: False, act=None,
                  text=ONE_PROFILE, end="10:40"):  # fmt: skip
    """`broken(tick, save)`: the save with this number in this tick fails; `rig.failed` counts them.
    `act(rig, tick)`: what happens before the tick. Returns the rig, the ticks at which a message
    went out or a statistic changed, and the statistics after each tick."""
    rig = Rig(tmp_path, now="07:40")
    rig.write(text=text)
    rig.provider.world = world(0)
    tick = count = rig.failed = 0
    save = rig.store.save

    def flaky(state):
        nonlocal count
        count += 1
        if broken(tick, count):
            rig.failed += 1
            raise StorageError("disk full")
        save(state)

    rig.store.save = flaky
    await rig.rt.start()
    busy, stats = [], [rig.rt.commute_stats()]
    while rig.clock.t < at(end):
        tick, count, before = tick + 1, 0, len(rig.notifier.attempts)
        if tick == NEWS:
            rig.provider.world = world(late)
        if act:
            await act(rig, tick)
        if tick % 2:
            await rig.rt.poll_once()
        await rig.rt.watchdog_once()
        if phone and at("09:27") <= rig.clock.t < at("09:27") + STEP:
            await rig.rt.report_location("p1", LocationEvent("RTD", "enter", rig.clock.t))
        stats.append(rig.rt.commute_stats())
        if len(rig.notifier.attempts) > before or stats[-1] != stats[-2]:
            busy.append(tick)
        rig.clock.t += STEP
    return rig, busy, stats


def told(rig, start=0) -> Counter:
    """Without the app's own warnings, such as "the disk is full": those have no direction."""
    sent = rig.notifier.attempts[start:]
    return Counter((e.kind.name, e.text) for e in sent if e.direction)


FAULTS = {
    "one moment": lambda t: lambda tick, save: tick == t,
    "two moments": lambda t: lambda tick, save: tick in (t, t + 1),
    "the first save": lambda t: lambda tick, save: tick == t and save == 1,
    "the first two saves": lambda t: lambda tick, save: tick == t and save <= 2,
}


@pytest.mark.parametrize("fault", FAULTS)
@pytest.mark.parametrize(("late", "phone"), [(0, True), (8, False)])
async def test_a_failed_save_changes_nothing_the_user_sees(tmp_path, late, phone, fault):
    clean, busy, stats = await morning(tmp_path, late=late, phone=phone)
    kinds = {kind for kind, _ in told(clean)}
    assert {"ALL_GOOD", "AFTER_TRIP_NOTE"} <= kinds and ("DELAYED" in kinds) == (late > 0)
    assert stats[-1].journeys == 1
    wrong = {}
    for t in busy:
        rig, _, seen = await morning(tmp_path, late=late, phone=phone, broken=FAULTS[fault](t))
        assert rig.failed, f"no save failed in tick {t}"
        # from t + 2 on the disk works again and one more save was tried
        differ = [i for i in range(t + 2, len(stats)) if seen[i] != stats[i]]
        if told(rig) != told(clean) or differ:
            wrong[t] = (told(rig) - told(clean), told(clean) - told(rig), differ[:3])
    assert not wrong, f"tick of the fault: (sent too often, not sent, wrong statistics at) {wrong}"


@pytest.mark.parametrize("phone", [False, True])
async def test_skipping_the_rest_of_the_day_keeps_the_trip_that_was_made(tmp_path, phone):
    async def evening(skip):
        rig, _, stats = await morning(tmp_path, phone=phone)
        rig.clock.set("17:00")
        await rig.rt.poll_once()
        start = len(rig.notifier.attempts)
        if skip:
            assert await rig.rt.not_travelling("p1", rig.clock.t.date(), whole_day=True) is None
        await rig.run_until("17:56")
        assert stats[-1].journeys == 1 and rig.rt.commute_stats() == stats[-1]
        return told(rig, start)

    assert await evening(skip=False), "the way back must have a message to skip"
    assert not await evening(skip=True)


async def waiting_messages(tmp_path, first, then, late, sent_at):
    """What goes out after an outage that starts at `sent_at`, while the settings
    change from `first` to `then` during the outage."""
    after = []

    async def outage(rig, tick):
        if tick == sent_at:
            rig.notifier.fails = lambda e: True
        if tick == sent_at + 2 and first != then:
            rig.write(text=then)
            bump_mtime(rig.path)
            await rig.rt.reload_if_changed()
        if tick == sent_at + 3:
            rig.notifier.fails = lambda e: False
            after.append(len(rig.notifier.attempts))

    rig, _, _ = await morning(tmp_path, late=late, act=outage, text=first, end="09:00")
    return told(rig, after[0])


@pytest.mark.parametrize(
    ("late", "tick", "kind"), [(0, 9, "ALL_GOOD"), ("cancelled", NEWS, "CANCELLED")]
)
async def test_a_waiting_message_follows_a_switch_that_is_turned_off(tmp_path, late, tick, kind):
    on, busy, _ = await morning(tmp_path, late=late, end="09:00")
    kept = {t: await waiting_messages(tmp_path, ONE_PROFILE, ONE_PROFILE, late, t) for t in busy}
    assert kind in {k for k, _ in kept[tick]}, "a message that waited must still go out"
    proved = set()
    for switch in SWITCHES:
        off = profile(**{switch: False})
        without, _, _ = await morning(tmp_path, late=late, text=off, end="09:00")
        if told(without) == told(on):
            continue  # it changes no message of this morning
        for t in busy:
            want = await waiting_messages(tmp_path, off, off, late, t)
            if want == kept[t]:
                continue  # it changes no message that waits at this moment
            got = await waiting_messages(tmp_path, ONE_PROFILE, off, late, t)
            assert got == want, f"{switch} off while the message of tick {t} waits"
            proved.add((switch, t))
    assert ("leave_by", tick) in proved, "the comparison must see a switch that matters"
