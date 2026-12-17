import asyncio
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta

import httpx
import pytest
from builders import make_connection, make_leg
from runtime_rig import DAY, Rig, at

from train_commute_companion.budget import BudgetPhase, RequestGate
from train_commute_companion.calendar import TZ
from train_commute_companion.earlier_trains import Window, _calls, _outcome
from train_commute_companion.messages import RefusalKind, Refused
from train_commute_companion.model import Stations, TrainId
from train_commute_companion.providers.base import (
    AuthError,
    MalformedAnswer,
    RateLimited,
    ServerError,
    TrainCall,
    TrainRecord,
)
from train_commute_companion.providers.ns import NsProvider, map_train_record

CATALOGUE = Stations({"AAA": ("Alpha Central",), "UT": ("Utrecht Centraal",), "RTD": ()})
TRAIN = TrainId(DAY, "3611", at("06:41"))


def leg(dep, arr, number, **kw):
    """NS's planner calls a cancelled train NORMAL once it is due, so every leg here is clean."""
    got = make_leg("AAA", "UT", dep, arr, number=number, **kw)
    return replace(
        got,
        stops=(
            replace(got.board, uic="1"),
            *got.stops[1:-1],
            replace(got.alight, uic="2"),
        ),
    )


def record(scheduled, departed=None, *, notes=(), arrival_cancelled=False, **board):
    out = TrainCall("1", at(scheduled), departed=at(departed) if departed else None, **board)
    there = TrainCall("2", planned_arrival=at("08:30"), arrival_cancelled=arrival_cancelled)
    return TrainRecord((out, there), notes)


async def rig_at(tmp_path, now, legs):
    rig = Rig(tmp_path, now=now)
    rig.path.unlink()
    await rig.rt.start()
    rig.rt.known_stations = CATALOGUE
    rig.provider.world = [make_connection([x]) for x in legs]
    return rig


async def test_trains_own_record_decides_what_happened(tmp_path):
    rig = await rig_at(
        tmp_path,
        "09:00",
        [
            leg("05:40", "06:10", "1"),
            leg("07:00", "07:30", "2"),
            leg("07:10", "07:40", "3"),
            leg("07:20", "07:50", "4"),
            leg("07:25", "07:55", "5"),
            leg("07:55", "08:25", "6"),
        ],
    )
    size = {"carriages": 4, "seats": 374}
    rig.provider.records = {
        "2": record("07:00", departure_cancelled=True, notes=("Does not run past Utrecht",)),
        "3": record("07:10", "07:12", arrival_cancelled=True),
        "4": record("07:20"),
        "5": record("07:25", "07:26", crowd_forecast="medium", planned_seats=748, **size),
    }
    before = rig.rt.state, rig.store.writes

    result = await rig.rt.check_earlier_trains("Alpha Central", "ut", time(7, 25))

    assert isinstance(result, dict)
    assert [(t["train_number"], t["outcome"], t["departed"]) for t in result["trains"]] == [
        ("2", "cancelled", None),
        ("3", "cut_short", "07:12"),
        ("4", "unknown", None),
        ("5", "ran", "07:26"),
    ]
    assert (result["from_time"], result["until_time"]) == ("05:55", "07:25")
    last = result["trains"][-1]
    assert (last["carriages"], last["seats"], last["crowd_forecast"]) == (4, 374, "medium")
    text = result["text"]
    assert "Does not run past Utrecht" in text and "unknown if it ran" in text
    assert "4 carriages. 374 seats. Shorter than planned (748 seats)." in text
    assert (rig.rt.state, rig.store.writes) == before


@pytest.mark.parametrize("error", [ServerError("x"), RateLimited(), MalformedAnswer("x")])
async def test_failed_record_is_unknown_never_ran(tmp_path, error):
    rig = await rig_at(tmp_path, "09:00", [leg("08:00", "08:30", "1"), leg("08:20", "08:50", "2")])
    rig.provider.records = {"1": error, "2": record("08:20", "08:20")}

    result = await rig.rt.check_earlier_trains("AAA", "UT")

    assert isinstance(result, dict)
    assert result["trains"][0]["outcome"] == "unknown"
    if not isinstance(error, MalformedAnswer):  # the shared backoff holds the next request
        assert rig.provider.record_calls == ["1"]
        assert result["trains"][1]["outcome"] == "unknown"


async def test_look_back_stays_inside_today_and_never_passes_now(tmp_path):
    rig = await rig_at(
        tmp_path,
        "00:40",
        [
            leg("00:20", "00:50", "1", day=DAY - timedelta(days=1)),
            leg("00:45", "01:15", "2", day=DAY - timedelta(days=1)),
        ],
    )
    rig.provider.records = {"1": record("00:20")}

    result = await rig.rt.check_earlier_trains("AAA", "UT", time(23, 0))

    assert isinstance(result, dict)
    assert (result["from_time"], result["until_time"]) == ("00:00", "00:40")
    assert [t["train_number"] for t in result["trains"]] == ["1"]


async def test_keeps_searching_until_the_window_ends_and_says_what_it_left_out(tmp_path):
    minutes = [f"07:{m:02}" for m in range(30, 60, 5)] + [f"08:{m:02}" for m in range(0, 60, 5)]
    legs = [leg(dep, "09:30", str(i)) for i, dep in enumerate(minutes)]
    rig = await rig_at(tmp_path, "09:00", legs)
    rig.provider.records = {str(i): record(dep, dep) for i, dep in enumerate(minutes)}
    rig.provider.window = (at("08:00") - at("07:30")) * 1.01

    result = await rig.rt.check_earlier_trains("AAA", "UT")

    assert isinstance(result, dict)
    assert len(rig.provider.calls) == 4
    assert [t["scheduled"] for t in result["trains"]] == minutes[-6:]
    assert result["truncated"] and "Not every train" in result["text"]


async def test_shares_the_limit_and_reports_a_rejected_key(tmp_path):
    rig = await rig_at(tmp_path, "09:00", [])
    rig.provider.error = lambda _: AuthError("rejected")

    refused = await rig.rt.check_earlier_trains("AAA", "UT")
    assert isinstance(refused, Refused) and refused.kind is RefusalKind.RETRY
    assert "rejected your API key" in refused.text and rig.rt.key_rejected
    again = await rig.rt.check_trip("AAA", "UT")
    assert isinstance(again, Refused) and "30 seconds" in again.text


def ns_stop(uic, *, departed=None, cancelled=False, status="STOP", seats=551):
    side = {"plannedTime": "2026-10-27T06:41:00+0100", "cancelled": cancelled}
    stock = {"numberOfSeats": seats, "numberOfParts": 6}
    return {
        "stop": {"uicCode": uic},
        "status": status,
        "arrivals": [side],
        "departures": [
            {**side, "crowdForecast": "LOW"} | ({"actualTime": departed} if departed else {})
        ],
        "actualStock": stock,
        "plannedStock": stock,
    }


def test_ns_journey_maps_cancelled_calls_notes_and_length():
    payload = {
        "payload": {
            "productNumbers": ["3611"],
            "notes": [{"text": "Rijdt niet verder dan Nijmegen"}] * 2,
            "stops": [
                ns_stop("1", departed="2026-10-27T05:53:22+0100"),
                ns_stop("9", status="PASSING"),
                ns_stop("2", cancelled=True, seats=0),
            ],
        }
    }
    got = map_train_record(payload, TRAIN)
    first, second = got.calls
    assert first.departed is not None and first.seats == 551 and first.carriages == 6
    assert first.crowd_forecast == "low" and not first.departure_cancelled
    assert second.departure_cancelled and second.arrival_cancelled
    assert second.departed is None and second.seats is None  # NS sends 0 for "not known"
    assert got.notes == ("Rijdt niet verder dan Nijmegen",)


@pytest.mark.parametrize(
    "payload", [None, {}, {"payload": {}}, {"payload": {"productNumbers": ["1"], "stops": []}}]
)
def test_ns_journey_refuses_an_unreadable_or_other_train(payload):
    with pytest.raises(MalformedAnswer):
        map_train_record(payload, TRAIN)


def outcome(*calls, now="09:00"):
    """The outcome of the 08:12 from the boarding station, given its record."""
    board, alight = _calls(leg("08:12", "08:40", "42"), TrainRecord(calls), at(now))
    return _outcome(board, alight)


def test_only_this_visit_on_this_day_proves_that_the_train_ran():
    ran = TrainCall("1", at("08:12"), departed=at("08:13"))
    there = TrainCall("2", planned_arrival=at("08:40"))
    assert outcome(ran, there) == "ran"
    cancelled = TrainCall("1", at("08:12"), departure_cancelled=True)
    assert (
        outcome(cancelled, TrainCall("1", at("08:58"), departed=at("08:58")), there) == "cancelled"
    )
    tomorrow = timedelta(days=1)
    assert (
        outcome(TrainCall("1", at("08:12") + tomorrow, departed=at("08:13") + tomorrow), there)
        == "unknown"
    )
    assert outcome(ran, there, now="08:12") == "unknown"  # still an estimate
    assert outcome(ran) == outcome(there, ran) == "unknown"  # no later call at the destination
    assert outcome(ran, TrainCall("2")) == "unknown"  # NS recorded no arrival there
    missed = replace(there, arrival_cancelled=True)
    early = replace(there, planned_arrival=at("08:30"))
    assert outcome(ran, early, missed) == "cut_short"  # the scheduled visit counts, not the first
    late = replace(there, planned_arrival=at("08:50"))
    assert outcome(ran, early, late) == "unknown"


@pytest.mark.parametrize(
    ("now", "until", "end"),
    [
        (datetime(2026, 10, 25, 4, 0, tzinfo=TZ), time(2, 50), "01:50Z"),
        (datetime(2026, 10, 25, 2, 55, tzinfo=TZ), time(2, 50), "00:50Z"),
        (datetime(2026, 3, 29, 5, 0, tzinfo=TZ), time(2, 30), "01:00Z"),
    ],
)
def test_window_around_a_clock_change(now, until, end):
    window = Window.ending(now, until)
    assert f"{window.until.astimezone(UTC):%H:%M}Z" == end
    assert window.until.astimezone(UTC) - window.start.astimezone(UTC) <= timedelta(minutes=90)


def test_last_minute_of_the_window_counts():
    window = Window.ending(at("09:00"), time(8, 12))
    assert window.holds(at("08:12") + timedelta(seconds=30))
    assert not window.holds(at("08:13"))


async def test_trains_that_share_a_minute_survive_paging(tmp_path):
    legs = [leg("07:30", "08:30", "1"), leg("08:00", "09:00", "2"), leg("08:00", "09:10", "3")]
    rig = await rig_at(tmp_path, "09:00", legs)
    real = rig.provider.trips

    async def one_page(q):  # two trips per page
        got = await real(q)
        later = [c for c in got.connections if c.legs[0].train.planned_departure >= q.at]
        return replace(got, connections=tuple(later[:2]))

    rig.provider.trips = one_page
    rig.provider.records = {x.train.train_number: TrainRecord(()) for x in legs}
    result = await rig.rt.check_earlier_trains("AAA", "UT")
    assert isinstance(result, dict)
    assert [t["train_number"] for t in result["trains"]] == ["1", "2", "3"]


async def test_midnight_during_the_check_gives_no_stale_answer(tmp_path):
    rig = await rig_at(tmp_path, "23:59", [])
    rig.provider.hook = lambda _: rig.clock.jump(2)
    result = await rig.rt.check_earlier_trains("AAA", "UT")
    assert isinstance(result, Refused) and result.kind is RefusalKind.RETRY


@pytest.mark.parametrize("status", [401, 403, 500, 503])
async def test_failing_record_endpoint_never_pauses_the_live_polls(status):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(status))
    ) as client:
        provider = NsProvider("mock-key", client, lambda: at("09:00"))
        gate = RequestGate(provider, lambda: at("09:00"))
        assert await gate.listing(lambda: provider.train_record(TRAIN), "x") == "provider"
        assert gate.budget.allow(at("09:00"), live=True)
        assert gate.budget.phase(at("09:00")) is BudgetPhase.OPEN


@pytest.mark.parametrize("error", [RateLimited(), ServerError("x"), AuthError("x")])
async def test_failed_question_never_holds_back_a_live_poll(tmp_path, error):
    rig = await rig_at(tmp_path, "09:00", [leg("08:00", "08:30", "1")])
    rig.provider.error = lambda _: error
    assert isinstance(await rig.rt.check_earlier_trains("AAA", "UT"), Refused)
    assert rig.rt._gate.budget.allow(rig.clock.now(), live=False)
    assert not rig.rt._on_demand.budget.allow(rig.clock.now(), live=False)


async def test_question_waits_while_the_live_polls_back_off(tmp_path):
    rig = await rig_at(tmp_path, "09:00", [leg("08:00", "08:30", "1")])
    rig.rt._gate.budget = rig.rt._gate.budget.on_result(RateLimited(), rig.clock.now(), None)
    calls = len(rig.provider.calls)
    assert isinstance(await rig.rt.check_earlier_trains("AAA", "UT"), Refused)
    assert len(rig.provider.calls) == calls


async def test_question_never_touches_the_live_key_or_budget(tmp_path, monkeypatch):
    rig = Rig(tmp_path, now="09:00")
    await rig.rt.start()

    async def broken():
        raise AuthError("x")

    monkeypatch.setattr(rig.provider, "stations", broken)
    assert isinstance(await rig.rt.check_earlier_trains("AAA", "UT"), Refused)
    assert not rig.rt.key_rejected
    assert rig.rt._gate.budget.allow(rig.clock.now(), live=False)


async def test_full_page_of_one_minute_is_reported_as_incomplete(tmp_path):
    legs = [leg("08:00", "08:30", str(i)) for i in range(3)]
    rig = await rig_at(tmp_path, "08:20", legs)
    real = rig.provider.trips

    async def two(q):
        got = await real(q)
        due = [c for c in got.connections if c.legs[0].train.planned_departure >= q.at]
        return replace(got, connections=tuple(due[:2]))

    rig.provider.trips = two
    rig.provider.records = {str(i): record("08:00", "08:00") for i in range(3)}
    result = await rig.rt.check_earlier_trains("AAA", "UT")
    assert isinstance(result, dict) and len(result["trains"]) == 2 and result["truncated"]


async def test_slow_station_list_ends_at_the_deadline(tmp_path, monkeypatch):
    rig = Rig(tmp_path, now="09:00")
    rig.path.unlink()
    await rig.rt.start()
    monkeypatch.setattr("train_commute_companion.runtime.DEADLINE_S", 0.01)
    monkeypatch.setattr(rig.provider, "stations", lambda: asyncio.sleep(5))
    refused = await rig.rt.check_earlier_trains("AAA", "UT")
    assert isinstance(refused, Refused) and refused.kind is RefusalKind.RETRY
