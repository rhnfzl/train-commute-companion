"""What today's earlier trains did: ran, were cancelled or were cut short, and how long they were."""

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, time, timedelta
from enum import StrEnum
from typing import Any

from train_commute_companion.calendar import TZ, hhmm, resolve_local, to_utc
from train_commute_companion.catalogue import MessageLanguage, message
from train_commute_companion.model import Leg, Stations, TrainId
from train_commute_companion.providers.base import ProviderAnswer, TrainCall, TrainRecord

LOOK_BACK = timedelta(minutes=90)
MAX_TRAINS = 6  # each train costs one NS request
MAX_SEARCHES = 4  # NS returns about five trips per search
DEADLINE_S = 15  # the local relay gives up after 20


class Outcome(StrEnum):
    RAN = "ran"
    CANCELLED = "cancelled"
    CUT_SHORT = "cut_short"  # left here, but did not reach the traveller's stop
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class Window:
    start: datetime
    until: datetime

    @classmethod
    def ending(cls, now: datetime, until: time | None) -> "Window":
        """Today only: NS drops the cancellations and real departure times of earlier days.
        `until` counts to the end of its minute; a time that occurs twice (clock change) means
        the latest one that has passed."""
        instant = to_utc(now)
        day = now.astimezone(TZ).date()
        end = instant
        if until is not None:
            first, again = (
                resolve_local(day, until, edge="start"),
                resolve_local(day, until, edge="end"),
            )
            passed = [t for t in (to_utc(first), to_utc(again)) if t <= instant]
            if passed:
                end = min(max(passed) + timedelta(seconds=59), instant)
        start = max(end - LOOK_BACK, to_utc(datetime.combine(day, time(), TZ)))
        return cls(start.astimezone(TZ), end.astimezone(TZ))

    def holds(self, at: datetime) -> bool:
        return to_utc(self.start) <= to_utc(at) <= to_utc(self.until)


def _scheduled(leg: Leg) -> datetime:
    return leg.board.planned_departure or leg.train.planned_departure


def first_legs(answers: Sequence[ProviderAnswer]) -> list[Leg]:
    """Each train NS offered from the origin once, in order of its scheduled departure."""
    legs: dict[TrainId, Leg] = {}
    for answer in answers:
        for route in answer.connections:
            leg = route.legs[0]
            if leg.train.train_number and not leg.alternative_transport:
                legs.setdefault(leg.train, leg)
    return sorted(legs.values(), key=lambda leg: to_utc(_scheduled(leg)))


def next_search(answer: ProviderAnswer, window: Window) -> tuple[datetime | None, bool]:
    """Where to continue when NS's page ends before the window does, and if no train can have
    been missed. From the last departure itself, as more trains may share it. A page with nothing
    later has to move on a minute, and may have left out trains of the minute it leaves."""
    if not answer.connections:
        return None, True
    at = to_utc(answer.query.at)
    last = max(to_utc(_scheduled(route.legs[0])) for route in answer.connections)
    following = last if last > at else at + timedelta(minutes=1)
    return (
        None if following > to_utc(window.until) else following.astimezone(TZ),
        last > at,
    )


def _calls(
    leg: Leg, record: TrainRecord | None, now: datetime
) -> tuple[TrainCall | None, TrainCall | None]:
    """The boarding and alighting calls: the same station at the scheduled time, then the first
    later call at the other station. A train can visit a station twice, and its number runs
    again tomorrow."""
    calls = record.calls if record else ()
    for i, call in enumerate(calls):
        if (
            call.uic == leg.board.uic
            and call.planned_departure is not None
            and to_utc(call.planned_departure) == to_utc(_scheduled(leg))
        ):
            if call.departed is not None and to_utc(call.departed) > to_utc(now):
                call = replace(call, departed=None)  # an estimate, not a departure
            later = [
                c
                for c in calls[i + 1 :]
                if c.uic == leg.alight.uic and c.planned_arrival is not None
            ]
            planned = leg.alight.planned_arrival
            same = [
                c
                for c in later
                if planned and c.planned_arrival and to_utc(c.planned_arrival) == to_utc(planned)
            ]
            # two visits and neither at the scheduled time: no telling which one was meant
            return call, same[0] if same else later[0] if len(later) == 1 else None
    return None, None


def _outcome(board: TrainCall | None, alight: TrainCall | None) -> Outcome:
    """The trip planner forgets a cancellation once the train is due, so only the train's own
    record counts, and one with a gap never makes a train that ran."""
    if board is None:
        return Outcome.UNKNOWN
    if board.departure_cancelled:
        return Outcome.CANCELLED
    if board.departed is None or alight is None:
        return Outcome.UNKNOWN
    return Outcome.CUT_SHORT if alight.arrival_cancelled else Outcome.RAN


@dataclass(frozen=True, slots=True)
class EarlierTrain:
    train_number: str
    category: str
    to: str
    scheduled: str
    departed: str | None
    outcome: Outcome
    crowd_forecast: str | None
    carriages: int | None
    seats: int | None
    planned_seats: int | None
    notes: tuple[str, ...]

    def text(self, language: MessageLanguage) -> str:
        line = message(
            "earlier.train",
            language,
            time=self.scheduled,
            train=" ".join(filter(None, (self.category, self.train_number))),
            destination=self.to,
            outcome=message(f"earlier.{self.outcome}", language, time=self.departed or ""),
        )
        if self.outcome is not Outcome.CANCELLED:
            if self.carriages:
                line += message("earlier.carriages", language, count=self.carriages)
            if self.seats:
                line += message("earlier.seats", language, count=self.seats)
                if self.planned_seats and self.seats < self.planned_seats:
                    line += message("earlier.shorter", language, count=self.planned_seats)
        if self.crowd_forecast and self.outcome is not Outcome.CANCELLED:
            line += message("trip.crowd", language, level=self.crowd_forecast)
        return line + "".join(f" NS: {note}." for note in self.notes)


def _train(
    leg: Leg, record: TrainRecord | None, now: datetime, catalogue: Stations
) -> EarlierTrain:
    board, alight = _calls(leg, record, now)
    outcome = _outcome(board, alight)
    code = leg.alight.code
    return EarlierTrain(
        train_number=leg.train.train_number,
        category=leg.category,
        to=next(iter(catalogue.labels.get(code, ())), leg.alight.name),
        scheduled=hhmm(_scheduled(leg)),
        departed=hhmm(board.departed) if board and board.departed else None,
        outcome=outcome,
        crowd_forecast=board.crowd_forecast if board else None,
        carriages=board.carriages if board else None,
        seats=board.seats if board else None,
        planned_seats=board.planned_seats if board else None,
        notes=record.notes if record else (),
    )


def earlier_result(
    legs: Sequence[Leg],
    records: Mapping[TrainId, TrainRecord],
    origin: str,
    destination: str,
    window: Window,
    now: datetime,
    catalogue: Stations,
    *,
    truncated: bool,
    language: MessageLanguage = "en",
) -> dict[str, Any]:
    trains = [_train(leg, records.get(leg.train), now, catalogue) for leg in legs]
    names = {code: catalogue.name(code) for code in (origin, destination)}
    start, until = hhmm(window.start), hhmm(window.until)
    lines = [
        message("trip.route", language, origin=names[origin], destination=names[destination]),
        message("earlier.window", language, start=start, until=until),
        *(train.text(language) for train in trains),
    ]
    if not trains:
        lines.append(message("earlier.none", language))
    if truncated:
        lines.append(message("earlier.truncated", language))
    day: date = window.until.date()
    return {
        "status": "ok" if trains else "no_trains",
        "date": day.isoformat(),
        "from_time": start,
        "until_time": until,
        "origin": {"code": origin, "name": names[origin]},
        "destination": {"code": destination, "name": names[destination]},
        "trains": [asdict(train) for train in trains],
        "truncated": truncated,
        "text": "\n".join(lines),
    }
