"""What today's earlier trains did: ran, were cancelled or were cut short, and how long they were."""

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta
from enum import StrEnum
from typing import Any

from train_commute_companion.calendar import TZ, hhmm, to_utc
from train_commute_companion.catalogue import MessageLanguage, message
from train_commute_companion.model import Leg, Stations, TrainId
from train_commute_companion.providers.base import ProviderAnswer, TrainCall, TrainRecord

LOOK_BACK = timedelta(minutes=90)
MAX_TRAINS = 6  # each train costs one NS request
MAX_SEARCHES = 3  # NS returns about five trips per search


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
        """Today only: NS drops the cancellations and real departure times of earlier days."""
        local = now.astimezone(TZ)
        end = local if until is None else datetime.combine(local.date(), until, TZ)
        if to_utc(end) > to_utc(local):
            end = local
        midnight = datetime.combine(local.date(), time(), TZ)
        start = (to_utc(end) - LOOK_BACK).astimezone(TZ)
        return cls(start if to_utc(start) > to_utc(midnight) else midnight, end)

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


def next_search(answer: ProviderAnswer, window: Window) -> datetime | None:
    """Where to continue when NS's page ends before the window does."""
    legs = first_legs((answer,))
    if not legs:
        return None
    last = to_utc(_scheduled(legs[-1]))
    # a page without progress would be asked for again and again
    if last <= to_utc(answer.query.at) or last >= to_utc(window.until):
        return None
    return (last + timedelta(minutes=1)).astimezone(TZ)


def _outcome(board: TrainCall | None, alight: TrainCall | None) -> Outcome:
    """The trip planner forgets a cancellation once the train is due, so only the train's own
    record counts, and a departure without a reported time is never called a train that ran."""
    if board is None:
        return Outcome.UNKNOWN
    if board.departure_cancelled:
        return Outcome.CANCELLED
    if board.departed is None:
        return Outcome.UNKNOWN
    if alight is not None and alight.arrival_cancelled:
        return Outcome.CUT_SHORT
    return Outcome.RAN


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
        if self.carriages and self.seats and self.outcome is not Outcome.CANCELLED:
            line += message("earlier.length", language, carriages=self.carriages, seats=self.seats)
            if self.planned_seats and self.seats < self.planned_seats:
                line += message("earlier.shorter", language, seats=self.planned_seats)
        if self.crowd_forecast and self.outcome is not Outcome.CANCELLED:
            line += message("trip.crowd", language, level=self.crowd_forecast)
        return line + "".join(f" NS: {note}." for note in self.notes)


def _train(leg: Leg, record: TrainRecord | None, catalogue: Stations) -> EarlierTrain:
    calls = {call.uic: call for call in record.calls} if record else {}
    board = calls.get(leg.board.uic or "")
    outcome = _outcome(board, calls.get(leg.alight.uic or ""))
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
    catalogue: Stations,
    *,
    truncated: bool,
    language: MessageLanguage = "en",
) -> dict[str, Any]:
    trains = [_train(leg, records.get(leg.train), catalogue) for leg in legs]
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
