"""The runtime around the pure core: polling, the independent watchdog, the shared request
budget, look-ahead, transactional reload and the restart reconcile (7.1, 7.11, 7.12 rules 5,
10, 11, 12, 14, 21, 22, 5.2, 7.13). The pure modules take time and data as arguments; I/O lives
here, in store.py, budget.py, providers/ns.py, webhook_send.py, cli.py and replay.py."""

import asyncio
import functools
import logging
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from functools import partial
from pathlib import Path
from time import monotonic
from typing import Any
from uuid import uuid4

from train_commute_companion import daily_brief, works_digest
from train_commute_companion.advice import (
    advice_query,
    advise,
    still_advised,
    usual_arrival,
)
from train_commute_companion.arrival import planning_query
from train_commute_companion.budget import POLL_DEADLINE, POLL_EVERY_S, RequestGate
from train_commute_companion.calendar import TZ, Clock, hhmm, resolve_local, to_utc
from train_commute_companion.catalogue import MessageLanguage, common_language, message, phrase
from train_commute_companion.checked_alternatives import (
    Check,
    CheckedAlternatives,
    checked_text,
    option_check,
    option_clause,
    without_option,
)
from train_commute_companion.choice import ChoiceTarget, choice_target, named_connections
from train_commute_companion.classify import current_run, evidence, expected_departure, find_leg
from train_commute_companion.compensation import ArrivalError, arrival_text, confirm
from train_commute_companion.compensation_state import ArrivalPrompt, JourneyRecord
from train_commute_companion.delivery import (
    APP_WARNINGS,
    JOURNEY_WARNINGS,
    BindingPhase,
    DeliveryVerdict,
    binding_phase,
    deliver,
    pending_journey_warnings,
    primary_delivery_verdict,
    revalidate,
)
from train_commute_companion.disruptions import (
    LEGACY_PRIMARY,
    PENDING_PRIMARY,
    context_enabled,
    disruptions_received,
    disruptions_told,
    notice_events,
    suppress_disruption_destinations,
    update_disruptions,
)
from train_commute_companion.earlier_trains import (
    DEADLINE_S,
    MAX_SEARCHES,
    MAX_TRAINS,
    Window,
    earlier_result,
    first_legs,
    next_search,
)
from train_commute_companion.health import (
    FRESH_FOR,
    WatchedLeg,
    blindness,
    board_blind,
    board_health,
    offline,
)
from train_commute_companion.history import (
    HISTORY_ALERTS,
    STATS_PERIODS,
    CommuteStats,
    HistoryFlag,
    commute_stats,
    history_row,
    retained_history,
    stats_text,
)
from train_commute_companion.ledger import (
    OBSERVED,
    EpisodeTransition,
    LiveLedger,
    PollMemory,
)
from train_commute_companion.lifecycle import (
    Choose,
    PollAnswers,
    SetPrompt,
    UserAction,
    apply_action,
    arrival_follow_query,
    boarding_origin,
    find_next_good,
    guess,
    is_resolved,
    location_queries,
    make_event,
    merged_pool,
    on_location,
    on_poll,
    origin_answer,
    other_station_candidate,
    pick_prompt,
    place_zone,
    queries_needed,
    quiet_watch,
    remember_prompt,
    target_occurrence,
    unproven_station,
    whole_day_keys,
)
from train_commute_companion.lifecycle_end import (
    arrival_evidence,
    may_archive,
    on_tick,
    reported_destination_arrival,
)
from train_commute_companion.lifecycle_lock import unfinished_leg
from train_commute_companion.location import DEPARTURE_REMINDER_WINDOW, LocationEvent
from train_commute_companion.lookahead import forget_pending, rebase_on_edit, reset_on_edit
from train_commute_companion.lookahead_probe import service_date
from train_commute_companion.lookahead_run import (
    ProbedRun,
    apply_run,
    directions_due,
    probe_direction,
)
from train_commute_companion.match import usual_connection
from train_commute_companion.messages import (
    RefusalKind,
    Refused,
    compact_missed_text,
    leave_by,
    name_stations,
    no_journey,
)
from train_commute_companion.model import (
    FOLLOW_LIMIT,
    AlertEvent,
    AlertFacts,
    AlertSettings,
    BriefRow,
    Config,
    Connection,
    Ctx,
    DatedSchedule,
    Direction,
    DirectionState,
    EventKind,
    Leaving,
    Leg,
    LegKind,
    LegState,
    LocationSettings,
    NotificationChannel,
    NotTravelling,
    Obligation,
    Observation,
    OccurrenceKey,
    Profile,
    ProfileProblem,
    Provenance,
    SentAlert,
    Severity,
    Stations,
    TrainId,
    alert_facts,
    direction_key,
    display_name,
    okey,
    present,
)
from train_commute_companion.navigation import boarding_station, station_links
from train_commute_companion.news import all_good, forget_ended, news_of, severity
from train_commute_companion.notification_policy import (
    arrival_prompt_enabled,
    channels_for,
    enabled,
    routing_ready,
)
from train_commute_companion.notify import (
    NotificationPaused,
    NotificationSuppressed,
    Notifier,
    RoutedDelivery,
    WebhookPort,
    destination_id,
)
from train_commute_companion.partner_eta import partner_text
from train_commute_companion.profile import load_config, parse_profiles
from train_commute_companion.profile_schedule import update_schedule
from train_commute_companion.providers.base import (
    ActiveDisruptions,
    PlannedWorks,
    Pool,
    Provider,
    ProviderAnswer,
    Query,
    TrainRecord,
)
from train_commute_companion.providers.weather import (
    WeatherProvider,
    WeatherView,
    weather_alert_lines,
)
from train_commute_companion.quick_trip import resolve_station, trip_result
from train_commute_companion.recovery_runtime import RecoveryController
from train_commute_companion.recovery_state import (
    ORIGINAL_ROUTINE,
    RecoveryOffer,
    SelectedRecovery,
)
from train_commute_companion.revisions import (
    baseline_on,
    commute_day_for,
    effective_profile,
    find_profile,
    frozen,
    inherited_preferences,
    occurrence_ctx,
    profile_for,
    routing_profile,
    same_route,
    signature_for,
)
from train_commute_companion.runtime_state import (
    AuthEpisode,
    AuthPhase,
    OccurrenceRequest,
    PendingEditPhase,
    ReloadControl,
    ReloadPhase,
    ResultPhase,
    RouteDecision,
    RuntimeLifecycle,
    RuntimePhase,
    route_decision,
)
from train_commute_companion.schedule import dated_schedule, schedules_active
from train_commute_companion.state import (
    HISTORY_CLEARED,
    BaselineHistory,
    Commitment,
    LockSource,
    LookAheadLedger,
    OccurrenceState,
    PollFailure,
    PollRecord,
    is_sent,
    mark_sent,
    mark_sent_live,
)
from train_commute_companion.state_writer import Change, StateWriter
from train_commute_companion.store import PersistedState, StorageError, Store
from train_commute_companion.tasks import RefreshTask
from train_commute_companion.timetable_receipts import (
    adoption_correction,
    lookahead_received,
    prune_adoptions,
    restore_adoptions,
)
from train_commute_companion.travel_changes import (
    active_travel_schedules,
    new_regular_conflict,
    request_hash,
    valid_request_id,
)
from train_commute_companion.travel_changes import (
    prepare as prepare_travel_change,
)
from train_commute_companion.travel_plans import plan_dict, plan_suppresses, plan_text
from train_commute_companion.travelling import resume
from train_commute_companion.vehicle import VehicleProvider, VehicleWatch
from train_commute_companion.vehicle_monitor import VehicleMonitor
from train_commute_companion.view import OccurrenceView, RuntimeView, occurrence_view, runtime_view
from train_commute_companion.wake_alarm import (
    WAKE_CHECK_INTERVAL,
    WakeCandidate,
    WakeEvidence,
    WakeSampleKey,
    WakeSlot,
    earlier_wake,
    observe_wake,
    usual_problem,
    wake_slots,
)
from train_commute_companion.weather_allowance import WeatherAllowance, weather_allowance
from train_commute_companion.webhook import event_id
from train_commute_companion.webhook_queue import CopyQueue

log = logging.getLogger(__name__)

WATCHDOG_EVERY_S = 30
FILE_EVERY_S = 10
LOOKAHEAD_AT = time(6, 0)
LOOKAHEAD_TRIP_INTERVAL = timedelta(seconds=2)
TRAVEL_PREVIEW_DAYS = 30
_APP = "app"  # profile name on application warnings, which belong to no profile
_HISTORY_AGE = timedelta(days=30)
_HISTORY_LIMIT = 100
_NO_HISTORY = (
    APP_WARNINGS
    | HISTORY_ALERTS
    | {
        EventKind.AT_STATION,
        EventKind.STATION_ASK,
        EventKind.STATION_REMEMBER,
        EventKind.STATION_NAVIGATION,
        EventKind.ARRIVAL_PROMPT,
    }
)


def _retained_alerts(rows: Iterable[SentAlert], now: datetime) -> tuple[SentAlert, ...]:
    by_id: dict[str, SentAlert] = {}
    for row in rows:
        if to_utc(now) - to_utc(row.created_at) >= _HISTORY_AGE:
            continue
        by_id.setdefault(row.id, row)
    # Rank by creation so another receipt cannot move an old alert back into the cap.
    return tuple(
        sorted(by_id.values(), key=lambda row: (to_utc(row.created_at), row.id), reverse=True)[
            :_HISTORY_LIMIT
        ]
    )


class _ObsoleteLookahead(Exception):
    """A profile reload ends a background run before its next request."""


def _reasons(errors: Sequence[ProfileProblem]) -> str:
    return "; ".join(f"{e.path}: {e.message}" for e in errors)


def _lock_trains(s: OccurrenceState) -> tuple[TrainId, ...]:
    """The lock's identity for the gap count (Q5): only a relock restarts it."""
    return () if s.lock is None else tuple(x.train for x in s.lock.legs)


def fresh_state(key: OccurrenceKey, revision: int, baseline: int | None) -> OccurrenceState:
    return OccurrenceState(
        key=key,
        generation=0,
        route_revision=revision,
        settings_revision=revision,
        baseline_version=baseline,
        direction_state=DirectionState.IDLE,
        lock=None,
        retained=(),
        travelling=False,
        tap_at=None,
        at_station=False,
        errand_deadline=None,
        not_travelling=False,
        cancellation_history=(),
        missing_sent=False,
        all_good_evaluated=False,
    )


class _LoggingNotifier:
    def __init__(
        self,
        inner: Notifier,
        log_to: list[AlertEvent],
    ) -> None:
        self._inner, self._log = inner, log_to

    async def send(self, event: AlertEvent) -> bool:
        try:
            ok = await self._inner.send(event)
        except (NotificationPaused, NotificationSuppressed):
            raise
        except Exception:  # a raising shell is a failed attempt, retried by the watchdog
            log.exception("notifier failed")
            return False
        if ok:
            self._log.append(event)
        return ok


def _advice_told(
    st: PersistedState,
    told: Sequence[tuple[Obligation, bool]],
    accepted: Sequence[tuple[Obligation, str]],
) -> PersistedState:
    """7.6: the advice episode a finished LEAVE_NOW belongs to is delivered once sent, and
    ended silently once dropped unsent, so the same train can be advised again."""
    occs = dict(st.occurrences)
    for o, sent in told:
        k = None if o.occurrence is None else okey(o.occurrence)
        s = None if k is None else occs.get(k)
        a = None if s is None else s.advice
        if k is None or s is None or a is None or a.sent_at is None:
            continue
        if a.advised_train != o.event.train or to_utc(a.sent_at) != to_utc(o.event.created_at):
            continue  # an older episode's message
        targets = frozenset(target for copy, target in accepted if copy.id == o.id)
        if sent or not a.delivered:
            occs[k] = replace(s, advice=a.accept_delivery(targets) if sent else a.withdraw())
    return replace(st, occurrences=occs)


def _restarted(st: PersistedState) -> PersistedState:
    """A loaded state as a start runs it (rule 11). Every delivered fact counts as last reported,
    so the reconcile poll ends the ones that ended (a recurrence is news again): one told outside
    a healthy poll has no `live:` mark yet, and neither has any fact of a file written before those
    marks. Every occurrence gets its own fixed schedule, which is a no-op once it has one."""
    occs = {}
    for k, s in st.occurrences.items():
        keys = dict(s.alert_keys)
        mark_sent_live(keys)
        occs[k] = frozen(st, replace(s, alert_keys=keys))

    def primary_only(obligation: Obligation) -> Obligation:
        if obligation.target_ids is not None:
            return obligation
        # Old state proves no auxiliary authentication scope. Keep only deferred phone binding.
        return replace(obligation, target_ids=frozenset(), primary_target_pending=True)

    return replace(
        st,
        occurrences=occs,
        obligations=tuple(primary_only(o) for o in st.obligations),
        lookahead={
            key: replace(ledger, pending=tuple(primary_only(o) for o in ledger.pending))
            for key, ledger in st.lookahead.items()
        },
    )


async def every(clock: Clock, seconds: float, step: Callable[[], Awaitable[None]]) -> None:
    """Runs `step` on fixed start times `seconds` apart (7.1: a poll every 2 min, not 2 min
    after the last one ended). A step that overran a whole interval starts again at once."""
    due = to_utc(clock.now())
    while True:
        try:
            await step()
        except Exception:  # one failing loop must not stop the others (rule 12)
            log.exception("runtime step failed")
        due += timedelta(seconds=seconds)
        now = to_utc(clock.now())
        due = max(due, now)
        await clock.sleep((due - now).total_seconds())


async def _run_together(*steps: Coroutine[Any, Any, None]) -> None:
    """`gather` that owns its children: when one raises, the error propagates as it is and the
    others are cancelled and awaited first; a plain gather would leave them running."""
    tasks = [asyncio.create_task(s) for s in steps]
    try:
        await asyncio.gather(*tasks)
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _rebased(
    st: PersistedState, old: Config | None, new: Config, today: date
) -> tuple[dict[str, BaselineHistory], dict[str, LookAheadLedger]]:
    """The baselines and look-ahead ledgers after a profile file edit."""
    baselines, ledgers = dict(st.baselines), dict(st.lookahead)
    for p in new.profiles:
        q = find_profile(old, p.id)
        # removed and added again: its old history goes, so it starts from the file like a
        # new profile (a first configuration has no earlier profiles to forget)
        if q is None:
            for d in Direction if old is not None else ():
                baselines.pop(direction_key(p.id, d), None)
                ledgers.pop(direction_key(p.id, d), None)
            continue
        for d in Direction:
            dk = direction_key(p.id, d)
            hist = baselines.get(dk)
            if dk in ledgers:
                ledger = reset_on_edit(q, p, d, hist or BaselineHistory(), ledgers[dk], today)
                if not same_route(q, p):  # rule 5(c) drops its pending messages
                    ledger = forget_pending(ledger)
                if daily_brief.itinerary_changed(q, p, d, today + timedelta(days=1)):
                    ledger = replace(
                        ledger, last_evening=None, last_evening_attempt=None, evening_failures=0
                    )
                ledgers[dk] = ledger
            if hist is not None:
                baselines[dk] = rebase_on_edit(q, p, d, hist, today)
    return baselines, ledgers


def _survivors(
    xs: Iterable[Obligation],
    finished: set[str],
    kept: Mapping[str, Obligation],
    marks: set[str],
) -> tuple[Obligation, ...]:
    return tuple(
        replace(o, webhook_copied=True) if o.id in marks else o
        for o in (kept.get(x.id, x) for x in xs if x.id not in finished)
    )


class Runtime:
    """What its public methods return: a user action (`act`, `leaving`, `not_travelling`,
    `choose_at`) None when written, else its `Refused`; a query (`stations`) None for no answer."""

    def __init__(
        self,
        *,
        profile_path: Path,
        store: Store,
        provider: Provider,
        notifier: Notifier,
        clock: Clock,
        # True: with no station list, codes are never accepted unchecked (5.2, 5.3): the stored
        # configuration runs and an edit waits. False: replays and tests, which have no list
        require_stations: bool,
        known_stations: frozenset[str] | None = None,
        on_stations: Callable[[frozenset[str]], object] | None = None,
        lookahead_at: time = LOOKAHEAD_AT,
        webhooks: WebhookPort | None = None,
        primary_destination: Callable[[], str | None] | None = None,
        arrival_recipient: Callable[[], str | None] | None = None,
        wake_destination: Callable[[], str | None] = lambda: None,
        wake_ready: Callable[[], Awaitable[bool]] | None = None,
        weather: WeatherProvider | None = None,
        primary_destination_scope: Callable[[str], bool] = lambda destination: False,
        park_primary_pin: Callable[[str], bool] = lambda destination: False,
        legacy_adoption_destination: Callable[[], str | None] = lambda: LEGACY_PRIMARY,
        profile_setup: bool = False,
        send_partner_eta: Callable[[str, str, Callable[[], bool]], Awaitable[None]] | None = None,
        excluded_profiles: Callable[[], frozenset[str]] = frozenset,
        routed_delivery: RoutedDelivery | None = None,
    ) -> None:
        # Omitted only for legacy clients and replay rigs. Shells supply actual recipient IDs.
        self._primary_destination = primary_destination or (lambda: LEGACY_PRIMARY)
        self._wake_destination = wake_destination
        self._wake_ready = wake_ready
        self._primary_destination_scope = primary_destination_scope
        self._park_primary_pin = park_primary_pin
        self._legacy_adoption_destination = legacy_adoption_destination
        self._primary_in_flight: Obligation | None = None
        self._in_flight_opted_out = False
        self._arrival_recipient = arrival_recipient or primary_destination or (lambda: None)
        self._routed_delivery = routed_delivery
        self._target_pins: dict[str, Obligation] = {}
        self._navigation_answers: dict[str, tuple[ProviderAnswer, ...]] = {}
        self._path = profile_path
        self._profile_setup = profile_setup
        self._send_partner_eta = send_partner_eta
        self._excluded_profiles = excluded_profiles
        self._queue = CopyQueue(
            webhooks,
            clock.now,
            self._save_rest,
            self._waits,
            lambda held: self._held_ledger if held else self._ledger,
            lambda copy: self._writer.copy_audience_written(copy),
            self._prepare_copy_alternative,
        )
        self._writer = StateWriter(
            store,
            self._queue,
            self._storage_note,
            self._suppress_primary,
            self._latch_optout,
            prune=self._prune_for_write,
        )
        self._lookahead_at = lookahead_at
        self._reload = ReloadControl()
        self._same_station_warnings: set[tuple[str, str]] = set()
        self._lifecycle = RuntimeLifecycle()
        self._store = store
        self._provider = provider
        self.events_log: list[AlertEvent] = []
        self._notifier = _LoggingNotifier(notifier, self.events_log)
        self._clock = clock
        self.known_stations = known_stations
        self._gate = RequestGate(provider, clock.now)
        self._on_demand = RequestGate(provider, clock.now, self._gate)
        self._next_quick_trip = float("-inf")
        self._checked = CheckedAlternatives(self._gate)
        self._lookahead_slot = asyncio.Lock()
        self._next_lookahead_trip: datetime | None = None
        self._active_feed: tuple[datetime, ActiveDisruptions] | None = None
        self._mtime: int | None = None
        self._auth = AuthEpisode()
        self._memory = PollMemory()
        self._vehicle_monitor = (
            VehicleMonitor(provider, self._gate, clock.now, self._vehicle_watches)
            if isinstance(provider, VehicleProvider)
            else None
        )
        self._vehicle_refresh = RefreshTask(self._refresh_vehicles, coalesce=True)
        self._weather = weather
        self._weather_lock = asyncio.Lock()
        self._weather_refresh = RefreshTask(self._refresh_weather, coalesce=True)
        self._partner_refresh = RefreshTask(self.partner_eta_once, coalesce=True)
        self._digest_refresh = RefreshTask(self.works_digest_once, coalesce=False)
        self._digest_attempts: dict[str, datetime] = {}
        self._wake_refresh = RefreshTask(self.wake_once, coalesce=False)
        self._wake_attempts: dict[WakeSampleKey, datetime] = {}
        self._wake_evidence: dict[WakeSampleKey, WakeEvidence] = {}
        self._wake_recipients: dict[WakeSampleKey, str] = {}
        self._sending = asyncio.Lock()

        def read() -> PersistedState:
            return self._writer.st

        self._ledger = LiveLedger(
            read,
            read,
            self._memory,
            clock.now,
            lambda: self.available_channels,
            format_event=self._delivery_event,
            primary_enabled_for=self._primary_enabled_for,
            departure_weather=self._station_weather,
        )
        self._held_ledger = LiveLedger(
            read,
            self._writer.judged_state,
            self._memory,
            clock.now,
            lambda: self.available_channels,
            format_event=self._delivery_event,
            primary_enabled_for=self._primary_enabled_for,
            departure_weather=self._station_weather,
        )
        # an edit waiting for the station list retries it under the shared budget
        self._require_stations = require_stations
        self._on_stations = on_stations
        self._stations_tried: datetime | None = None
        # profile id -> location source epoch, bumped on every accepted location change (8):
        # an event read under an older epoch is dropped, even after a switch back (A, B, A)
        self._loc_epoch: dict[str, int] = {}
        self._recovery = RecoveryController(
            self._writer,
            self._gate,
            clock.now,
            self._ctx,
            self.view,
            self._recovery_notice,
            self._deliver,
        )

    # --- configuration and context ---

    @property
    def available_channels(self) -> frozenset[NotificationChannel]:
        channels: set[NotificationChannel] = {"primary"}
        if self._queue.port is not None:
            channels.update(self._queue.port.channels.values())
        return frozenset(channels)

    def _routing_ready_in(self, state: PersistedState, o: Obligation) -> bool:
        p = routing_profile(state, o.event.profile_id, o.route_revision)
        return p is None or routing_ready(
            p.alerts, o.event.kind, self.available_channels, look_ahead=o.look_ahead is not None
        )

    @property
    def config(self) -> Config | None:
        return self._writer.st.config

    @property
    def state(self) -> PersistedState:
        return self._writer.st

    @property
    def refusal(self) -> str | None:
        """Why the last reload refused the file (or waits for the station list); None if not."""
        return self._reload.refusal

    @property
    def store_ok(self) -> bool:
        return self._writer.store_ok

    @property
    def key_rejected(self) -> bool:
        return self._auth.phase is AuthPhase.REJECTED

    @property
    def started(self) -> bool:
        return self._lifecycle.phase is RuntimePhase.RUNNING

    @property
    def requests(self) -> int:
        return self._gate.requests + self._on_demand.requests

    def now(self) -> datetime:
        return self._clock.now()

    def commute_stats(self, days: int = 30, profile_id: str | None = None) -> CommuteStats:
        st = self._writer.st
        today = self.now().astimezone(TZ).date()
        rows = (
            row
            for row in st.commute_history.values()
            if (profile_id is None or row.key.profile_id == profile_id)
            and (p := routing_profile(st, row.key.profile_id)) is not None
            and p.alerts.commute_stats
        )
        return commute_stats(rows, today - timedelta(days=days - 1), today)

    def clear_commute_history(self) -> bool:
        st = self._writer.st
        return self._writer.commit_strict(
            replace(
                st,
                # a finished trip still held by its open window must not write its row again
                occurrences={
                    k: replace(s, alert_keys={**s.alert_keys, HISTORY_CLEARED: "1"})
                    if k in st.commute_history
                    else s
                    for k, s in st.occurrences.items()
                },
                commute_history={},
                commute_recap_weeks={},
                obligations=tuple(o for o in st.obligations if o.event.kind not in HISTORY_ALERTS),
            ),
            discard_copy_kinds=HISTORY_ALERTS,
        )

    async def preview_trip(self, query: Query) -> ProviderAnswer | PollFailure:
        return await self._gate.trips(query, live=False, window_end=None)

    async def check_commute(
        self, profile_id: str, direction: Direction, day: date
    ) -> dict[str, str]:
        """Read the next day's timetable for a regular commute."""
        state, now = self.state, self.now()
        profile = find_profile(state.config, profile_id)
        if (
            day != now.astimezone(TZ).date() + timedelta(days=1)
            or profile is None
            or direction not in daily_brief.directions_on(state, profile, day)
        ):
            return {}
        works = await self._fetch_works() or PlannedWorks((), "unknown")
        run = await self._probe_lookahead(profile, direction, works, day=day)
        current, checked = self.state, self.now()
        if (
            current.config != state.config
            or current.travel_revision != state.travel_revision
            or direction not in daily_brief.directions_on(current, profile, day)
            or day != checked.astimezone(TZ).date() + timedelta(days=1)
        ):
            return {}
        row = daily_brief.build_row(
            profile,
            direction,
            day,
            daily_brief.schedule(state, profile, direction, day).first_departure,
            None,
            () if run is None else run.results,
            False,
            works,
            None,
            None,
            checked,
        )
        return {
            "date": day.isoformat(),
            "service_date": row.service_date.isoformat(),
            "details": row.details,
        }

    def list_travel_plans(self) -> dict[str, Any]:
        return {
            "plans": [
                {**plan_dict(p), "text": plan_text(p)} for p in self.state.travel_plans.values()
            ]
        }

    async def preview_travel_connection(
        self, plan_id: str, direction: Direction, day: date | None
    ) -> tuple[date, DatedSchedule, str, ProviderAnswer | None, Connection | None] | Refused:
        state, now = self.state, self.now()
        plan = state.travel_plans.get(plan_id)
        if plan is None:
            return Refused("Saved travel plan not found. Use list_travel_plans for its ID.")
        if direction is Direction.RETURN and not plan.has_return:
            return Refused("This travel plan has no return journey.")
        profile = inherited_preferences(state, plan.profile)
        journey = profile.journey(direction)
        local_today = now.astimezone(TZ).date()
        first = local_today - timedelta(days=journey.day_offset)
        last = first + timedelta(days=TRAVEL_PREVIEW_DAYS)
        if day is not None:
            if not first <= day <= last:
                return Refused(
                    f"Travel lookahead covers today through {TRAVEL_PREVIEW_DAYS} days ahead."
                )
            if not plan.runs(day):
                return Refused("This travel plan does not run on the requested date.")
            dates: Iterable[date] = (day,)
        else:
            dates = plan.dates(first, last)
        upcoming = ((date_, dated_schedule(profile, direction, date_, None)) for date_ in dates)
        selected = next(((d, s) for d, s in upcoming if to_utc(s.window_end) > to_utc(now)), None)
        if selected is None:
            return Refused("This travel plan has no upcoming journey in the requested period.")
        day, schedule = selected
        ctx = Ctx(profile, direction, schedule, None, now)
        start = schedule.first_departure
        if journey.exact_train is None:
            start = max(start, now, key=to_utc)
        deadline = (
            resolve_local(schedule.key.service_date, journey.arrive_by, edge="end")
            if journey.arrive_by is not None
            else None
        )
        query = Query.for_profile(
            profile,
            profile.origin(direction),
            profile.destination(direction),
            deadline or start,
            search_for_arrival=deadline is not None,
        )
        key = okey(schedule.key)
        occurrence = state.occurrences.get(key)
        cached = self._memory.boards.get(key, ())
        cached_answer = max(
            (
                a
                for a in cached
                if occurrence is not None
                and occurrence.route_revision == -plan.revision
                and a.query == query
                and timedelta() <= to_utc(now) - to_utc(a.fetched_at) < FRESH_FOR
            ),
            key=lambda a: to_utc(a.fetched_at),
            default=None,
        )
        source = "cache" if cached_answer is not None else "ns"
        answer: ProviderAnswer | PollFailure
        if cached_answer is not None:
            answer = cached_answer
        else:
            answer = await self._on_demand.trips(
                query, live=False, window_end=None, deadline=to_utc(now) + timedelta(seconds=15)
            )
            if self.state.travel_plans.get(plan_id) != plan:
                return Refused(
                    "The travel plan changed during the lookup. Try again.", RefusalKind.RETRY
                )
        if isinstance(answer, str):
            return day, schedule, source, None, None
        fresh = replace(ctx, now=self.now())
        connection = find_next_good(
            fresh_state(schedule.key, -plan.revision, None),
            fresh,
            answer,
            earliest=True,
            preview=True,
        )
        return day, schedule, source, answer, connection

    def travel_change_receipt(self, request_id: str) -> dict[str, Any] | None:
        receipt = self.state.travel_receipts.get(request_id)
        return receipt.result(request_id) if receipt is not None else None

    def preview_travel_plan(self, change: object) -> dict[str, Any]:
        prepared = prepare_travel_change(self.state, change, self.now(), self.known_stations)
        return prepared if isinstance(prepared, dict) else prepared.review()

    def save_travel_plan(
        self, change: object, review_token: str, request_id: str
    ) -> dict[str, Any]:
        if not valid_request_id(request_id):
            return {"status": "invalid", "text": "The request ID is invalid."}
        state = self.state
        try:
            digest = request_hash(change)
        except ValueError as error:
            return {"status": "invalid", "text": str(error)}
        if (receipt := state.travel_receipts.get(request_id)) is not None:
            if receipt.request_hash == digest:
                return receipt.result(request_id)
            return {
                "status": "invalid",
                "text": "That request ID already belongs to another change.",
            }
        prepared = prepare_travel_change(state, change, self.now(), self.known_stations)
        if isinstance(prepared, dict):
            return prepared
        if review_token != prepared.snapshot_hash:
            return {"status": "stale", "text": "The travel plan changed. Review the change again."}
        if prepared.plan_id == "travel-pending":
            pid = "travel-" + request_hash(request_id)[:16]
            if pid in state.travel_plans or find_profile(state.config, pid) is not None:
                return {"status": "invalid", "text": "This request conflicts with another plan ID."}
            prepared = replace(prepared, plan_id=pid)
        candidate, receipt = prepared.apply(state, request_id)
        removed = {state.occurrences[key].key for key in prepared.remove_occurrences}
        if not self._writer.commit_strict(candidate, discard_copies=removed):
            return {"status": "retry", "text": "The change was not saved. Try again."}
        for key in prepared.remove_occurrences:
            self._memory.forget(key)
            self._navigation_answers.pop(key, None)
        self._recovery.invalidate()
        return receipt.result(request_id)

    def _profile_for(self, s: OccurrenceState) -> Profile | None:
        return profile_for(self._writer.st, s)

    def _ctx(self, s: OccurrenceState, now: datetime) -> Ctx | None:
        if s.key.profile_id in self._excluded_profiles():
            return None
        p = self._profile_for(s)
        if p is None or p.home_station == p.work_station:
            return None
        return occurrence_ctx(self._writer.st, s, now)

    def recent_alerts(self) -> tuple[SentAlert, ...]:
        """The private Today page reads only history for profiles that currently allow it."""
        enabled = {
            p.id for p in (self.config.profiles if self.config else ()) if p.alerts.alert_history
        }
        return tuple(
            row
            for row in _retained_alerts(self.state.alert_history, self._clock.now())
            if row.profile_id in enabled
        )

    def view(self) -> RuntimeView:
        """A frozen snapshot for shells (5.4): nothing in it changes as the runtime goes on. It
        shows the written state (rule 22); an unsent alert counts whether written or not."""
        now = self._clock.now()
        snapshot = runtime_view(
            self._writer.st,
            self._memory.boards,
            now,
            started=self.started,
            refusal=self.refusal,
            store_ok=self._writer.store_ok,
            key_rejected=self.key_rejected,
            undelivered=self._writer.undelivered(),
            requests=self.requests,
            location_epochs=self._loc_epoch,
            positions=self._provider.positions,
        )
        snapshot = replace(
            snapshot,
            commute_statistics={
                p.id: self.commute_stats(30, p.id)
                for p in snapshot.profiles
                if p.alerts.commute_stats
            },
            commute_totals={days: self.commute_stats(days) for days in STATS_PERIODS.values()}
            if any(p.alerts.commute_stats for p in snapshot.profiles)
            else {},
            occurrences=tuple(
                self._with_weather(
                    replace(
                        o,
                        recovery_offer=self._recovery.offer_for(o.key),
                        replacement_plans=self._recovery.plans_for(o.key) or o.replacement_plans,
                        navigation=self._navigation(self.state.occurrences[okey(o.key)], now)[1],
                    ),
                    snapshot.profiles,
                    now,
                )
                for o in snapshot.occurrences
            ),
        )
        if self._vehicle_monitor is None:
            return snapshot
        watches = {
            okey(state.key): self._vehicle_watch(state, now)
            for state in self._writer.st.occurrences.values()
        }
        return replace(
            snapshot,
            occurrences=tuple(
                replace(occurrence, train_context=self._vehicle_monitor.snapshot(watch, now))
                if (watch := watches.get(okey(occurrence.key))) is not None
                else occurrence
                for occurrence in snapshot.occurrences
            ),
        )

    @staticmethod
    def _weather_points(o: OccurrenceView) -> tuple[tuple[str, datetime], ...]:
        if o.not_travelling:
            return ()
        selected = o.selected_recovery
        if selected is not None and selected.status == "active":
            steps = selected.itinerary.steps
            if not steps:
                return ()
            return (
                (steps[0].origin.station_code, steps[0].departure),
                (steps[-1].destination.station_code, steps[-1].arrival),
            )
        if o.resolved or not o.legs:
            return ()
        first, last = o.legs[0], o.legs[-1]
        arrival = last.arrival or last.planned_arrival
        return (
            (first.board, first.departure or first.planned_departure),
            *(((last.alight, arrival),) if arrival is not None else ()),
        )

    def _station_weather(self, station: str, when: datetime, now: datetime) -> WeatherView | None:
        point = self._provider.positions.get(station)
        if self._weather is None or point is None:
            return None
        return self._weather.snapshot(station, point, when, now)

    def _weather_views(
        self,
        o: OccurrenceView,
        profiles: Sequence[Profile],
        now: datetime,
    ) -> tuple[WeatherView, ...]:
        profile = next((p for p in profiles if p.id == o.key.profile_id), None)
        if self._weather is None or profile is None or not profile.alerts.weather:
            return ()
        return tuple(
            weather
            for station, when in self._weather_points(o)
            if (weather := self._station_weather(station, when, now)) is not None
        )

    def _with_weather(
        self, o: OccurrenceView, profiles: Sequence[Profile], now: datetime
    ) -> OccurrenceView:
        weather = self._weather_views(o, profiles, now)
        allowance = None
        if weather and o.leave_by is not None and self._allowance_ready(o):
            state = self._writer.st.occurrences[okey(o.key)]
            profile = self._profile_for(state)
            if profile is not None:
                departure = next((w for w in weather if w.station == o.legs[0].board), None)
                if departure is not None:
                    allowance = weather_allowance(
                        o.leave_by, profile.journey(o.key.direction).buffer_min, departure, now
                    )
        return replace(o, weather=weather, weather_allowance=allowance)

    def _allowance_ready(self, o: OccurrenceView) -> bool:
        state = self._writer.st.occurrences.get(okey(o.key))
        profile = None if state is None else self._profile_for(state)
        return bool(
            state is not None
            and profile is not None
            and profile.alerts.weather_allowance
            and profile.alerts.weather
            and profile.alerts.leave_by
            and not state.at_station
            and not state.travelling
            and not o.not_travelling
            and not o.resolved
            and o.legs
            and o.legs[0].progress in (LegState.PENDING, LegState.BOARDING)
            and not (o.selected_recovery is not None and o.selected_recovery.status == "active")
        )

    def _navigation(
        self,
        state: OccurrenceState,
        now: datetime,
        event: AlertEvent | None = None,
        *,
        checked: Connection | None = None,
    ) -> tuple[str, tuple[str, str] | None]:
        profile = routing_profile(self.state, state.key.profile_id, state.route_revision)
        if profile is None or not profile.alerts.navigate:
            return "", None
        if checked is not None:
            return checked.origin, station_links(self._provider.positions, checked.origin)
        key = okey(state.key)
        answers = self._navigation_answers.get(key, self._memory.boards.get(key, ()))
        ctx = (
            self._ctx(state, now)
            if event is not None and event.kind is EventKind.LEAVE_NOW
            else None
        )
        code = boarding_station(state, answers, now, event, ctx)
        return code, station_links(self._provider.positions, code)

    def _navigation_event(
        self, state: OccurrenceState, ctx: Ctx, *, train: TrainId | None = None
    ) -> AlertEvent | None:
        if self._destination(ctx.profile.id, EventKind.STATION_NAVIGATION) in (
            None,
            LEGACY_PRIMARY,
        ):
            return None
        station, maps = self._navigation(state, ctx.now)
        if maps is None:
            return None
        selected = state.selected_recovery if train is None else None
        facts = AlertFacts(
            recovery_selection=selected.id if selected else "",
            recovery_revision=selected.revision if selected else 0,
        )
        return make_event(
            ctx,
            EventKind.STATION_NAVIGATION,
            Severity.SILENT,
            phrase("navigation.open", station=station),
            train,
            key_facts=f"{facts.recovery_selection}:{facts.recovery_revision}:{train}",
            stated=facts,
        )

    def _notification_event(self, event: AlertEvent, connection: Connection | None) -> AlertEvent:
        event = self._with_notification_text(event, connection)
        if (
            event.kind
            not in (
                EventKind.ALL_GOOD,
                EventKind.LEAVE_NOW,
                EventKind.DELAYED,
                EventKind.PLATFORM_CHANGE,
                EventKind.STATION_NAVIGATION,
            )
            or event.direction is None
            or event.service_date is None
        ):
            return event
        key = OccurrenceKey(event.profile_id, event.direction, event.service_date)
        state = self._writer.judged_state().occurrences.get(okey(key))
        if state is None:
            return event
        _, maps = self._navigation(state, self.now(), event, checked=connection)
        return (
            event
            if maps is None
            else replace(event, facts=replace(alert_facts(event), navigation=maps))
        )

    def _option_check(self, event: AlertEvent, state: OccurrenceState) -> Check | None:
        ctx = self._ctx(state, self.now())
        if ctx is None:
            return None
        k = okey(state.key)
        boards = self._memory.boards.get(k, ())
        if event.kind is not EventKind.LEAVE_NOW:
            boards = self._memory.option_boards.get(k, boards)
        return option_check(event, state, ctx, boards)

    def _pending_check(self, o: Obligation, ledger: LiveLedger) -> Check | None:
        pending = ledger.pending_alternative(o)
        return None if pending is None else self._option_check(*pending)

    async def _prepare_alternative(
        self, o: Obligation, ledger: LiveLedger, allowed: Callable[[], bool]
    ) -> bool:
        check = self._pending_check(o, ledger)
        if check is None or check.query is None:
            return False
        if await self._checked.prepare(
            check, lambda: self._pending_check(o, ledger) if allowed() else None
        ):
            self._track_key_rejection("auth", okey(check.state.key), self.now())
        return True

    async def _prepare_copy_alternative(
        self, o: Obligation, held: bool, allowed: Callable[[], bool]
    ) -> None:
        await self._prepare_alternative(o, self._held_ledger if held else self._ledger, allowed)

    def _delivery_event(
        self, o: Obligation, event: AlertEvent, state: OccurrenceState | None
    ) -> AlertEvent | None:
        profile = routing_profile(self._writer.st, event.profile_id, o.route_revision)
        facts = alert_facts(event)
        advice = event.kind is EventKind.LEAVE_NOW
        option = facts.alternative
        connection = None
        if (
            profile is not None
            and profile.alerts.checked_alternatives
            and (
                advice or option is not None or (option_clause(event) and o.occurrence is not None)
            )
        ):
            check = None if state is None else self._option_check(event, state)
            answer = None if check is None else self._checked.answer(check)
            if check is not None and answer is not None:
                connection = check.confirmed(answer, advice=advice)
            if connection is not None and check is not None and answer is not None:
                text = checked_text(event, check, connection, answer.fetched_at)
            elif advice:
                return None
            else:
                cancellations = None
                if check is not None and answer is not None:
                    newer = tuple(
                        a for a in check.boards if to_utc(a.fetched_at) > to_utc(answer.fetched_at)
                    )
                    cancellations = check.cancellations((answer, *newer), facts.language)
                elif (
                    check is not None
                    and not check.option.route
                    and self._gate.budget.allow(self.now(), live=False)
                    and check.state.poll_records
                    and check.state.poll_records[-1].ok
                ):
                    cancellations = check.cancellations(check.boards, facts.language)
                text = without_option(event, cancellations)
            labels: Mapping[str, str] = getattr(self._provider, "station_labels", {})
            event = replace(event, text=name_stations(text, labels))
            if connection is None:
                return self._with_notification_text(event)
        return self._notification_event(event, connection)

    def _with_notification_text(
        self, event: AlertEvent, connection: Connection | None = None
    ) -> AlertEvent:
        if event.kind is EventKind.MISSED_FIRST_TRAIN:
            event = replace(event, text=compact_missed_text(event))
        routine = event.kind in (EventKind.ALL_GOOD, EventKind.AT_STATION)
        language = alert_facts(event).language
        leave_prefix = message("leave_by", language, time="")
        if self._weather is None or not (
            routine or leave_prefix in event.text or "Leave by " in event.text
        ):
            return event
        for o in self.view().occurrences:
            if (
                o.key.profile_id == event.profile_id
                and o.key.direction is event.direction
                and o.key.service_date == event.service_date
                and o.legs
                and event.train is not None
            ):
                if routine and (
                    o.legs[0].train_number != event.train.train_number
                    or o.legs[0].planned_departure != event.train.planned_departure
                ):
                    return event
                base, allowance = o.leave_by, o.weather_allowance
                weather = o.weather
                if (event.kind is EventKind.LEAVE_NOW or connection is not None) and (
                    self._allowance_ready(o)
                ):
                    base, allowance, weather = self._alternative_weather(event, o, connection)
                text = event.text
                if allowance is not None and base is not None:
                    target = leave_prefix + hhmm(base)
                    if target not in text:  # queued alerts may predate the language setting
                        target = message("leave_by", "en", time=hhmm(base))
                    text = text.replace(target, allowance.format(language), 1)
                stations = self.known_stations
                lines = (
                    weather_alert_lines(
                        weather, language, stations if isinstance(stations, Stations) else None
                    )
                    if routine or text != event.text
                    else []
                )
                return replace(event, text="\n".join((text, *lines)))
        return event

    def _alternative_weather(
        self, event: AlertEvent, o: OccurrenceView, connection: Connection | None
    ) -> tuple[datetime | None, WeatherAllowance | None, tuple[WeatherView, ...]]:
        state = self._writer.st.occurrences[okey(o.key)]
        profile = self._profile_for(state)
        assert profile is not None and self._weather is not None
        now = self.now()
        ctx = self._ctx(state, now)
        if connection is None:
            answers = self._memory.boards.get(okey(o.key), ())
            origin = None if ctx is None else origin_answer(answers, ctx, state)
            if origin is None or ctx is None or event.train is None:
                return None, None, ()
            connection = still_advised(
                state, ctx, origin, event.train, usual_arrival(state, ctx, origin)
            )
        if connection is None:
            return None, None, ()
        first = connection.legs[0]
        if first.board.code not in self._provider.positions:
            return None, None, ()
        obs = first.board.departure
        expected = obs.value if obs is not None and obs.provenance is Provenance.REPORTED else None
        buffer = profile.journey(o.key.direction).buffer_min
        base = leave_by(first.train.planned_departure, expected, buffer)
        weather = self._weather.snapshot(
            first.board.code,
            self._provider.positions[first.board.code],
            expected or first.train.planned_departure,
            now,
        )
        return base, weather_allowance(base, buffer, weather, now), (weather,)

    def _refresh_weather_soon(self) -> None:
        if self._weather is not None and self._lifecycle.phase not in (
            RuntimePhase.STOPPING,
            RuntimePhase.STOPPED,
            RuntimePhase.FAILED,
        ):
            self._weather_refresh.request()

    async def _refresh_weather(self, extra_stations: Iterable[str] = ()) -> None:
        if self._weather is None:
            return
        # Snapshot current switches and stations. Results are filtered again when read or sent.
        codes = dict.fromkeys(
            (*extra_stations, *(w.station for o in self.view().occurrences for w in o.weather))
        )
        stations = {s: self._provider.positions[s] for s in codes if s in self._provider.positions}
        try:
            async with self._weather_lock:
                await self._weather.refresh(stations)
        except Exception:
            log.exception("optional weather refresh failed")

    async def weather_idle(self) -> None:
        await self._weather_refresh.idle()

    async def stop_weather(self) -> None:
        await self._weather_refresh.stop()

    def _vehicle_watch(self, state: OccurrenceState, now: datetime) -> VehicleWatch | None:
        if state.not_travelling or is_resolved(state) or state.lock is None:
            return None
        health = board_health(state.poll_records, now)
        watched = unfinished_leg(state.lock)
        if (
            not health.fresh
            or health.consecutive_failures
            or watched is None
            or watched.state not in (LegState.PENDING, LegState.RIDING)
        ):
            return None
        answers = self._memory.boards.get(okey(state.key), ())
        run = current_run(answers, watched.train, watched.board_station, watched.alight_stop)
        if (
            run is None
            or run[1].kind not in (LegKind.OK, LegKind.DELAYED)
            or run[1].leg.alternative_transport
        ):
            return None
        checked = max(
            (
                answer.fetched_at
                for answer in answers
                if any(
                    leg.train == watched.train and leg.board.code == watched.board_station
                    for connection in answer.connections
                    for leg in connection.legs
                )
            ),
            key=to_utc,
            default=None,
        )
        return (
            None if checked is None else VehicleWatch(watched.train, watched.board_station, checked)
        )

    def _vehicle_watches(self) -> tuple[VehicleWatch, ...]:
        now = self._clock.now()
        return tuple(
            watch
            for state in self._writer.st.occurrences.values()
            if (watch := self._vehicle_watch(state, now)) is not None
        )

    def _refresh_vehicles_soon(self) -> None:
        if self._vehicle_monitor is None or self._lifecycle.phase in (
            RuntimePhase.STOPPING,
            RuntimePhase.STOPPED,
            RuntimePhase.FAILED,
        ):
            return
        self._vehicle_refresh.request()

    @property
    def _vehicle_task(self) -> asyncio.Task[None] | None:
        return self._vehicle_refresh.task

    async def _refresh_vehicles(self) -> None:
        monitor = self._vehicle_monitor
        if monitor is None:
            return
        try:
            await monitor.refresh(self._vehicle_watches())
        except Exception:
            log.exception("optional train context refresh failed")

    async def vehicle_context_idle(self) -> None:
        await self._vehicle_refresh.idle()

    async def stop_vehicle_context(self) -> None:
        await self._vehicle_refresh.stop()

    def _refresh_digest_soon(self) -> None:
        if self._lifecycle.phase not in (
            RuntimePhase.STOPPING,
            RuntimePhase.STOPPED,
            RuntimePhase.FAILED,
        ):
            self._digest_refresh.request()

    @property
    def _digest_task(self) -> asyncio.Task[None] | None:
        return self._digest_refresh.task

    async def works_digest_once(self) -> None:
        """Optional weekly checks share the NS budget and never block live polling."""
        config = self._writer.st.config
        if config is None or self._writer.waiting:
            return
        for profile in config.profiles:
            if (
                profile.home_station == profile.work_station
                or profile.id in self._excluded_profiles()
            ):
                continue
            start = self._clock.now()
            decision = works_digest.digest_decision(
                profile,
                start,
                self._writer.st.works_digest_weeks.get(profile.id),
                self._digest_attempts.get(profile.id),
            )
            if decision.phase is not works_digest.DigestPhase.DUE:
                continue
            week = present(decision.week)
            self._digest_attempts[profile.id] = start
            token = works_digest.profile_token(profile)
            deadline = to_utc(start) + timedelta(seconds=works_digest.TIME_LIMIT_S)

            async def fetch(
                queries: Sequence[Query], bound: datetime = deadline, pid: str = profile.id
            ) -> tuple[ProviderAnswer, ...] | PollFailure:
                async def before_trip() -> None:
                    if pid in self._excluded_profiles():
                        raise _ObsoleteLookahead

                return await self._gate.all_trips(
                    queries, False, None, deadline=bound, before_trip=before_trip
                )

            try:
                rows = await works_digest.check_week(
                    self._writer.st, profile, start, self._fetch_works, fetch, self._clock.now
                )
                current = find_profile(self._writer.st.config, profile.id)
                now = self._clock.now()
                if (
                    current is None
                    or profile.id in self._excluded_profiles()
                    or works_digest.profile_token(current) != token
                    or works_digest.due_week(
                        current, now, self._writer.st.works_digest_weeks.get(profile.id)
                    )
                    != week
                ):
                    continue
                message = works_digest.obligation(
                    profile, present(self._writer.st.config).revision, week, start, rows
                )
                candidate = replace(
                    self._writer.st,
                    works_digest_weeks={**self._writer.st.works_digest_weeks, profile.id: week},
                    obligations=(*self._writer.st.obligations, message),
                )
                if self._writer.commit_strict(candidate):
                    await self._deliver()
            except _ObsoleteLookahead:
                continue
            except Exception:
                log.exception("optional weekly planned-works digest failed")

    async def works_digest_idle(self) -> None:
        await self._digest_refresh.idle()

    async def stop_works_digest(self) -> None:
        await self._digest_refresh.stop()

    # --- the serialised writer: state, ledger and obligations in one save (rule 5, 22) ---

    def _route(self, profile_id: str, kind: EventKind | None = None) -> RoutedDelivery | None:
        route = self._routed_delivery
        return route if route is not None and route.routes(profile_id, kind) else None

    async def _refresh_destinations(self) -> None:
        if self._routed_delivery is not None:
            await self._routed_delivery.refresh()

    def _destination(self, profile_id: str, kind: EventKind | None = None) -> str | None:
        route = self._route(profile_id, kind)
        return self._primary_destination() if route is None else route.destination

    def _arrival_for(self, profile_id: str) -> str | None:
        route = self._route(profile_id, EventKind.ARRIVAL_PROMPT)
        return self._arrival_recipient() if route is None else route.destination

    def _wake_for(self, profile_id: str) -> str | None:
        route = self._route(profile_id, EventKind.WAKE_ALARM)
        return self._wake_destination() if route is None else route.wake_destination

    async def _send_to(self, event: AlertEvent, destination: str | None) -> bool:
        route = self._route(event.profile_id, event.kind)
        if route is None:
            return await self._notifier.send(event)
        return await route.send_to(event, destination)

    def _primary_enabled(
        self, settings: AlertSettings, profile_id: str, kind: EventKind | None = None
    ) -> bool:
        destination = self._destination(profile_id, kind)
        return (
            settings.ntfy_enabled
            or destination is None
            or not self._primary_destination_scope(destination)
        )

    def _primary_enabled_for(self, o: Obligation, settings: AlertSettings) -> bool:
        return self._primary_enabled(settings, o.event.profile_id, o.event.kind)

    def _suppress_primary(self, st: PersistedState, old: PersistedState) -> PersistedState:
        disabled = {
            p.id
            for p in (() if st.config is None else st.config.profiles)
            if not p.alerts.ntfy_enabled and self._route(p.id) is None
        }
        blocked = {
            o.id
            for o in (
                *old.obligations,
                *(o for ledger in old.lookahead.values() for o in ledger.pending),
            )
            if o.primary_suppressed
        }
        primary = self._primary_destination()
        scoped = primary is not None and self._primary_destination_scope(primary)
        st = suppress_disruption_destinations(
            st, old, disabled, primary if scoped else None, self._primary_destination_scope
        )
        if not disabled and not blocked:
            return st

        def suppress(o: Obligation) -> Obligation:
            if self._route(o.event.profile_id, o.event.kind) is not None:
                return o
            targets = o.target_ids or frozenset()
            if any(
                not self._primary_destination_scope(d)
                and (d == primary or self._park_primary_pin(d))
                for d in targets
            ):
                # A Telegram pin is unaffected by the ntfy switch, including earlier saved flags.
                return replace(o, primary_suppressed=False) if o.primary_suppressed else o
            if o.primary_suppressed:
                return o
            opted_out = o.event.profile_id in disabled and (
                any(self._primary_destination_scope(d) for d in targets)
                or (scoped and binding_phase(o) is not BindingPhase.BOUND)
            )
            return replace(o, primary_suppressed=True) if opted_out or o.id in blocked else o

        obligations = tuple(suppress(o) for o in st.obligations)
        ledgers = dict(st.lookahead)
        for key, ledger in st.lookahead.items():
            pending = tuple(suppress(o) for o in ledger.pending)
            if pending != ledger.pending:
                ledgers[key] = replace(ledger, pending=pending)
        if obligations == st.obligations and ledgers == st.lookahead:
            return st
        return replace(st, obligations=obligations, lookahead=ledgers)

    def _latch_optout(self, st: PersistedState) -> None:
        if self._primary_in_flight is not None:
            profile = find_profile(st.config, self._primary_in_flight.event.profile_id)
            if profile is not None and not self._primary_enabled(profile.alerts, profile.id):
                self._in_flight_opted_out = True

    def primary_send_allowed(self, event: AlertEvent) -> bool:
        """An app warning has no profile. A saved opt-out stays with the current send."""
        if not event.profile_id:
            return True
        st = self._writer.st
        profile = find_profile(st.config, event.profile_id)
        if profile is None or not self._primary_enabled(profile.alerts, profile.id, event.kind):
            return False
        active = self._primary_in_flight
        if active is None:
            return True
        return not self._in_flight_opted_out and any(
            o.id == active.id and not o.primary_suppressed for o in st.obligations
        )

    def _obligation(self, e: AlertEvent, s: OccurrenceState | None, now: datetime) -> Obligation:
        # a LEAVE_NOW has no fixed expiry: still_advised checks its current departure minus
        # buffer at send time (check_good), so a delayed escape train still catchable goes out
        if s is not None:
            revision = s.route_revision
        else:
            revision = self._writer.st.config.revision if self._writer.st.config else 0
        # one poll shares `now` and the key names neither profile nor direction (7.12 rule 6)
        d = e.direction.value if e.direction else ""
        targets = None
        if (
            e.kind is EventKind.EARLIER_TRAIN_WITHDRAWN
            and s is not None
            and (profile := self._profile_for(s)) is not None
            and profile.alerts.checked_alternatives
        ):
            targets = s.advice.accepted_targets if s.advice is not None else frozenset()
        return Obligation(
            id=f"{e.profile_id}|{d}|{e.key}|{e.severity.value}|{now.isoformat()}",
            event=e,
            occurrence=None if s is None else s.key,
            look_ahead=None,
            route_revision=revision,
            baseline_version=None if s is None else s.baseline_version,
            fact_key=e.key,
            expires_at=None,
            attempts=0,
            target_ids=targets,
        )

    def _app_obligation(self, kind: EventKind, body: str, now: datetime, tag: str) -> Obligation:
        e = AlertEvent(
            profile_id="",
            profile_name=_APP,
            direction=None,
            service_date=None,
            leg_index=None,
            kind=kind,
            severity=Severity.LOUD,
            train=None,
            text=f"{display_name(_APP)}: {body}",
            key=f"{kind.value}:{tag}:{now.isoformat()}",
            created_at=now,
        )
        return self._obligation(e, None, now)

    def _app_warning(self, kind: EventKind, body: str, now: datetime, tag: str = "") -> None:
        o = self._app_obligation(kind, body, now, tag)
        st = self._writer.st
        self._writer.propose(replace(st, obligations=(*st.obligations, o)))

    def _record(
        self,
        s: OccurrenceState,
        events: Sequence[AlertEvent],
        now: datetime,
        polled: bool,
        occs: Mapping[str, OccurrenceState],
    ) -> tuple[OccurrenceState, list[Obligation]]:
        """News (7.5) and escalation (rule 4) against the occurrence's delivery ledger.
        `polled`: the events are everything a healthy poll reports, so a reported fact it no
        longer reports has ended and leaves the ledger (a recurrence is news again).
        `occs`: the occurrences its alerts are told beside."""
        profile = routing_profile(self._writer.st, s.key.profile_id, s.route_revision)
        flags: set[HistoryFlag] = set()
        if profile is not None and profile.alerts.commute_stats:
            flags.update(s.history_flags)
            kinds = {event.kind for event in events}
            if kinds & {EventKind.CANCELLED, EventKind.CUT_SHORT}:
                flags.add("cancelled")
            if kinds & {EventKind.MISSED_FIRST_TRAIN, EventKind.MISSED_TRANSFER}:
                flags.add("missed")
            if EventKind.ROUTE_CHANGED in kinds or (
                s.lock is not None and s.lock.source in (LockSource.RELOCK, LockSource.MISSED)
            ):
                flags.add("moved")
        if flags != s.history_flags:
            s = replace(s, history_flags=frozenset(flags))
        if s.selected_recovery is not None and s.selected_recovery.status == "active":
            events = tuple(e for e in events if e.kind not in ORIGINAL_ROUTINE)
        profile = self._profile_for(s)
        if profile is not None and profile.alerts.checked_alternatives:
            events = self._replacement_check_in(profile, events)
        keys = dict(s.alert_keys)
        if polled:
            forget_ended(keys, events)
        out = news_of(keys, events, now)
        if not out:
            return (s if keys == s.alert_keys else replace(s, alert_keys=keys)), []
        twins = [
            x for x in occs.values()
            if x.key != s.key and x.key.profile_id == s.key.profile_id
            and x.key.direction is s.key.direction and not is_resolved(x)
        ]  # fmt: skip
        obligations = []
        # only the NS provider loads a station catalogue
        labels: Mapping[str, str] = getattr(self._provider, "station_labels", {})
        for e in out:
            mark_sent(keys, e.key, e.severity)
            facts = alert_facts(e)
            e = replace(
                e,
                text=name_stations(e.text, labels),
                facts=replace(
                    facts,
                    next_clause=name_stations(facts.next_clause, labels),
                    crowd_note=name_stations(facts.crowd_note, labels),
                ),
            )
            if twins:  # 7.13: alerts name the service date while two occurrences exist
                note = f" (service date {s.key.service_date.isoformat()})"
                e = replace(e, text=e.text + note, facts=replace(alert_facts(e), twin_note=note))
            obligations.append(self._obligation(e, s, now))
        return replace(s, alert_keys=keys), obligations

    def _replacement_check_in(
        self, profile: Profile, events: Sequence[AlertEvent]
    ) -> Sequence[AlertEvent]:
        for warning in events:
            facts = alert_facts(warning)
            option = facts.alternative
            if (
                option is None
                or not option.route
                or facts.on
                or warning.kind
                not in JOURNEY_WARNINGS | {EventKind.MISSED_FIRST_TRAIN, EventKind.MISSED_TRANSFER}
            ):
                continue
            settings = profile.alerts
            primary = self._primary_enabled(settings, profile.id, warning.kind)
            warned = channels_for(settings, warning.kind, primary_enabled=primary)
            updated = []
            for event in events:
                if event.kind in (EventKind.ALL_GOOD, EventKind.AT_STATION):
                    routine = channels_for(settings, event.kind, primary_enabled=primary)
                    if routine <= warned:
                        continue
                    event = replace(event, facts=replace(alert_facts(event), alternative=option))
                updated.append(event)
            return updated
        return events

    def _apply(
        self,
        changes: dict[str, tuple[OccurrenceState, Sequence[AlertEvent]]],
        polled: bool = False,
        kind: Change = Change.RECOMPUTED,
    ) -> None:
        now = self._clock.now()
        st = self._writer.st
        previous_occurrences = st.occurrences
        pending_records = self._writer.judged_state().journey_records
        occs = dict(st.occurrences)
        obligations = list(st.obligations)
        for k, (s, events) in changes.items():
            occs[k] = s  # twins see the occurrences written so far
            s, new = self._record(s, events, now, polled, occs)
            occs[k] = s
            obligations += new
        st = replace(st, occurrences=occs, obligations=tuple(obligations))
        records = dict(st.journey_records)
        for k, state in occs.items():
            profile = self._profile_for(state)
            if profile is None:
                continue
            previous = records.get(k)
            if previous is None:
                records[k] = JourneyRecord(
                    state.key,
                    profile.destination(state.key.direction),
                    state.original_plan,
                    state.route_revision,
                )
            elif previous.plan is None and state.original_plan is not None:
                records[k] = replace(previous, plan=state.original_plan)
            record = records[k]
            pending = pending_records.get(k)
            if (
                record.prompt is None
                and pending is not None
                and pending.prompt is not None
                and (pending.route_revision, pending.revision, pending.destination)
                == (record.route_revision, record.revision, record.destination)
            ):
                # The held notification still refers to the first prompt's ID.
                record = replace(record, prompt=pending.prompt)
            seen, train = arrival_evidence(state, profile)
            if (record.seen_at is None and seen) or (train and train != record.train_arrival):
                # the phone's first arrival is kept, though zone_reports later moves on; the
                # train's follows NS, so a revised arrival moves the minimum stay with it
                record = replace(
                    record,
                    seen_at=record.seen_at or seen,
                    train_arrival=train or record.train_arrival,
                )
            reported = reported_destination_arrival(state, record.destination)
            matches_report = (
                self._arrival_report_matches(state, record.destination, reported, now)
                if polled and k in changes and reported is not None
                else None
            )
            verified = None if reported is None else to_utc(reported)
            if matches_report is False or (
                matches_report is None and verified != record.reported_train_arrival
            ):
                verified = None
            record = replace(record, reported_train_arrival=verified)
            if record.prompt is not None:
                if (
                    reported is None
                    or to_utc(reported) != to_utc(record.prompt.at)
                    or matches_report is False
                ):
                    record = replace(record, prompt=replace(record.prompt, closed=True))
            elif polled and k in changes and verified is not None:
                previous_state = previous_occurrences.get(k)
                if (
                    previous_state is None
                    or reported_destination_arrival(previous_state, record.destination) is None
                ):
                    record, prompt = self._arrival_question(record, profile, verified, now)
                    if prompt is not None:
                        obligations.append(prompt)
            records[k] = record
        st = replace(st, journey_records=records, obligations=tuple(obligations))
        self._writer.commit(self._archived(st, now), kind)

    def _arrival_report_matches(
        self, state: OccurrenceState, destination: str, accepted: datetime, now: datetime
    ) -> bool | None:
        last = present(state.lock).legs[-1]
        answers = self._memory.boards.get(okey(state.key), ())
        run = current_run(answers, last.train, last.board_station, destination)
        if run is None or not timedelta(0) <= to_utc(now) - to_utc(run[0]) < FRESH_FOR:
            return None
        reports = [
            to_utc(arrival.value)
            for stop in run[1].leg.stops[1:]
            if stop.code == destination
            and (arrival := stop.arrival) is not None
            and arrival.provenance is Provenance.REPORTED
            and arrival.value is not None
        ]
        return all(value == to_utc(accepted) for value in reports) if reports else None

    def _arrival_question(
        self, record: JourneyRecord, profile: Profile, at: datetime, now: datetime
    ) -> tuple[JourneyRecord, Obligation | None]:
        target = self._arrival_for(profile.id)
        expires = to_utc(at) + timedelta(hours=2)
        if (
            target is None
            or not arrival_prompt_enabled(profile.alerts)
            or record.arrived_at is not None
            or record.plan is None
            or record.plan.source != "ns"
            or not to_utc(at) <= to_utc(now) < expires
            or to_utc(at) - to_utc(record.plan.planned_arrival) < timedelta(minutes=30)
        ):
            return record, None
        prompt = ArrivalPrompt(uuid4().hex, at, expires, target)
        key = record.key
        language = profile.alerts.language
        local = at.astimezone(TZ).isoformat(timespec="minutes")
        event = AlertEvent(
            profile.id,
            profile.name,
            key.direction,
            key.service_date,
            None,
            EventKind.ARRIVAL_PROMPT,
            Severity.SILENT,
            None,
            message(
                "arrival.question",
                language,
                name=display_name(profile.name),
                station=record.destination,
                time=local,
            ),
            f"arrival-prompt:{okey(key)}",
            now,
            AlertFacts(
                arrival_record=okey(key),
                arrival_revision=record.revision,
                prompt_id=prompt.id,
                choices=(
                    ("yes", message("arrival.yes", language)),
                    ("other", message("arrival.other", language)),
                ),
                language=language,
            ),
        )
        obligation = replace(
            self._obligation(event, None, now),
            expires_at=expires,
            target_ids=frozenset({target}),
            route_revision=record.route_revision,
        )
        return replace(record, prompt=prompt), obligation

    def _archived(self, st: PersistedState, now: datetime) -> PersistedState:
        """Rule 6: an occurrence leaves the store once it ended and its pending journey warnings
        were delivered; it stays until its window closed so it is not created again. Its history
        row and trip note do not wait for that: an accepted arrival is told once the trip ended."""
        if self._writer.waiting:
            return st  # A newer poll can have reopened an arrival while the store is down.
        occs = {}
        today = now.astimezone(TZ).date()
        history = dict(st.commute_history)
        notes = []
        owed = {
            o.fact_key for o in st.obligations if o.event.kind is EventKind.AFTER_TRIP_NOTE
        }  # a note can be saved before its row when a save failed
        for k, s in st.occurrences.items():
            ctx = occurrence_ctx(st, s, now)
            closed = ctx is None or to_utc(now) >= to_utc(ctx.schedule.window_end)
            if s.not_travelling and s.lock is not None:
                # skipped after its trip note: not a journey after all. A whole-day skip recreates
                # an archived trip without its lock: that finished journey keeps its row
                history.pop(k, None)
            if may_archive(s, now, pending_journey_warnings(st.obligations, s.key)):
                profile = routing_profile(st, s.key.profile_id, s.route_revision)
                record = st.journey_records.get(k)
                last = s.lock.legs[-1] if s.lock is not None else None
                arrival = (
                    last.accept_value
                    if last is not None
                    and record is not None
                    and last.state is LegState.DONE
                    and last.alight_stop == record.destination
                    else None
                )
                if (
                    profile is not None
                    and profile.alerts.commute_stats
                    and not s.not_travelling
                    and HISTORY_CLEARED not in s.alert_keys
                    and (closed or arrival is not None)
                    and record is not None
                    and (row := history_row(record, s.history_flags, arrival)) is not None
                ):
                    if (
                        k not in history
                        and k not in owed
                        and profile.alerts.after_trip_note
                        and arrival is not None
                        and arrival.astimezone(TZ).date() == today
                        and enabled(profile.alerts, EventKind.AFTER_TRIP_NOTE)
                    ):
                        language = profile.alerts.language
                        body = message("stats.recorded_arrival", language, time=hhmm(arrival))
                        delay = row.delay_seconds
                        if delay == 0:
                            body += message("stats.on_time", language)
                        elif delay is not None:
                            body += message("stats.delay", language, minutes=f"{delay / 60:g}")
                        notes.append(
                            self._history_alert(
                                profile,
                                EventKind.AFTER_TRIP_NOTE,
                                row.key.service_date,
                                k,
                                body,
                                now,
                                row.key.direction,
                            )
                        )
                    history[k] = row
                if closed:
                    self._memory.forget(k)
                    self._navigation_answers.pop(k, None)
                    continue
            occs[k] = s
        # snapshots are pruned on write
        held = {
            alert_facts(o.event).arrival_record
            for o in (*st.obligations, *(copy.obligation for copy in st.webhook_copies))
        }
        records = {
            key: record
            for key, record in st.journey_records.items()
            if key in occs or key in held or (today - record.key.service_date).days <= 120
        }
        retained = {okey(row.key): row for row in retained_history(history.values(), today)}
        return replace(
            st,
            occurrences=occs,
            journey_records=records,
            commute_history=retained,
            obligations=(*st.obligations, *notes),
        )

    def _history_alert(
        self,
        profile: Profile,
        kind: EventKind,
        day: date,
        key: str,
        text: str,
        now: datetime,
        direction: Direction | None = None,
    ) -> Obligation:
        event = AlertEvent(
            profile.id,
            profile.name,
            direction,
            day,
            None,
            kind,
            Severity.SILENT,
            None,
            f"{display_name(profile.name)}: {text}",
            key,
            now,
            AlertFacts(language=profile.alerts.language),
        )
        closing = resolve_local(
            now.astimezone(TZ).date() + timedelta(days=1), time.min, edge="start"
        )
        return replace(self._obligation(event, None, now), expires_at=closing)

    def _commute_recaps(self, now: datetime) -> None:
        local = now.astimezone(TZ)
        if local.weekday() != 6 or local.hour < 19 or self._writer.waiting:
            return
        st = self._writer.st
        if st.config is None:
            return
        today = local.date()
        marks = dict(st.commute_recap_weeks)
        queued = []
        for p in st.config.profiles:
            if (
                not p.alerts.commute_stats
                or not p.alerts.weekly_recap
                or marks.get(p.id) == today
                or not enabled(p.alerts, EventKind.WEEKLY_RECAP)
            ):
                continue
            stats = self.commute_stats(7, p.id)
            if stats.journeys:
                marks[p.id] = today
                queued.append(
                    self._history_alert(
                        p,
                        EventKind.WEEKLY_RECAP,
                        today,
                        f"commute-recap:{today}",
                        message("stats.this_week", p.alerts.language)
                        + stats_text(stats, p.alerts.language),
                        now,
                    )
                )
        if queued:
            self._writer.commit_strict(
                replace(st, commute_recap_weeks=marks, obligations=(*st.obligations, *queued))
            )

    async def _deliver(self) -> None:
        """Every pending obligation, revalidated right before sending (rule 5). Merges by id,
        so obligations added by another task while a send awaited are kept. Serialised: the
        poll, watchdog and file watch all deliver, and two passes would send one alert twice.
        The webhook copies go after, in a task of their own: a slow receiver never holds up a
        phone send or the loop that delivers (an alert's advice can expire)."""
        await self._refresh_destinations()
        async with self._sending:
            await self._deliver_pass()
        self._queue.post_soon()

    def _storage_note(self) -> Obligation:
        return self._app_obligation(
            EventKind.STORAGE_FAILED,
            "could not save state, alerts may repeat or be lost.",
            self._clock.now(),
            "",
        )

    def _prune_for_write(self, st: PersistedState) -> PersistedState:
        now = self._clock.now()
        day = now.astimezone(TZ).date()
        st = prune_adoptions(st, day, self._primary_in_flight)
        rows = _retained_alerts(st.alert_history, now)
        wakes = {pid: date for pid, date in st.wake_alarm_dates.items() if date >= day}
        cutoff = day - timedelta(days=1)
        partner_days = {key: date for key, date in st.partner_eta_days.items() if date >= cutoff}
        if (
            rows == st.alert_history
            and wakes == st.wake_alarm_dates
            and partner_days == st.partner_eta_days
        ):
            return st
        return replace(
            st, alert_history=rows, wake_alarm_dates=wakes, partner_eta_days=partner_days
        )

    def _history_row(self, o: Obligation, event: AlertEvent) -> SentAlert | None:
        # Station check-ins and prompts can name a station detected from the phone.
        if event.kind in _NO_HISTORY or not event.profile_id:
            return None
        profile = find_profile(self.config, event.profile_id)
        if profile is None or not profile.alerts.alert_history:
            return None
        identity, created = o.alert_history_origin or (event_id(o.id), o.event.created_at)
        # An earlier receipt can still be waiting for the next successful state write.
        if any(row.id == identity for row in self._writer.judged_state().alert_history):
            return None
        return SentAlert(
            identity, event.profile_id, event.kind, created, self._clock.now(), event.text
        )

    def _save_rest(self, received: Sequence[tuple[Obligation, str, AlertEvent]] = ()) -> None:
        """Writes the webhook rests now, synchronously, before a try's request leaves (rule 22:
        a failed write takes the same path as any other)."""
        advice = tuple((o, True) for o, _, _ in received if self._checked_advice(o))
        accepted = tuple(
            (o, target)
            for o, target, _ in received
            if o.event.kind in (EventKind.DISRUPTION, EventKind.DISRUPTION_CLEARED)
            or adoption_correction(o) is not None
            or self._checked_advice(o)
        )
        history = tuple(row for o, _, event in received if (row := self._history_row(o, event)))
        self._record_delivery(set(), {}, advice, True, accepted=accepted, history=history)

    def _checked_advice(self, o: Obligation) -> bool:
        if o.event.kind is not EventKind.LEAVE_NOW:
            return False
        profile = routing_profile(self._writer.st, o.event.profile_id, o.route_revision)
        return profile is not None and profile.alerts.checked_alternatives

    async def webhooks_idle(self) -> None:
        """Waits until no webhook pass runs (a clean shutdown, tests)."""
        await self._queue.idle()

    def _waits(self, o: Obligation) -> bool:
        """Not judged yet: written before this start (judged once the reconcile ran, rule 11),
        or judged on observations while its occurrence has no healthy answer (rule 5b)."""
        if (
            o.event.profile_id in self._excluded_profiles()
            or self._writer.correction_waits(o)
            or (
                not self._routing_ready_in(self._writer.st, o)
                and (o.event.kind is not EventKind.DAILY_BRIEF or self._ledger.fact_holds(o))
            )
        ):
            return True
        if self._lifecycle.holds(o.event.created_at):
            return True
        k = None if o.occurrence is None else okey(o.occurrence)
        return (
            o.event.kind in OBSERVED
            and k in self._writer.st.occurrences
            and k not in self._memory.boards
        )

    def _pin_targets(self, o: Obligation, ledger: LiveLedger) -> Obligation:
        remembered = self._target_pins.get(o.id)
        if binding_phase(o) is BindingPhase.UNBOUND and remembered is not None:
            o = replace(
                o,
                target_ids=remembered.target_ids,
                primary_target_pending=remembered.primary_target_pending,
                event=replace(
                    o.event,
                    facts=replace(
                        alert_facts(o.event),
                        disruption_targets=alert_facts(remembered.event).disruption_targets,
                    ),
                ),
            )
        selected = ledger.selected_channels(o)
        primary = self._destination(o.event.profile_id, o.event.kind)
        facts = alert_facts(o.event)
        source_targets = facts.disruption_targets
        event = o.event
        if source_targets is not None and PENDING_PRIMARY in source_targets and primary is not None:
            source_targets = (source_targets - {PENDING_PRIMARY}) | {primary}
            event = replace(event, facts=replace(facts, disruption_targets=source_targets))
        if binding_phase(o) is BindingPhase.UNBOUND:
            targets = frozenset(
                destination_id(self._queue.port, u)
                for u in (() if self._queue.port is None else self._queue.port.urls)
                if self._queue.port is not None and self._queue.port.channels[u] in selected
            )
            if primary is not None and "primary" in selected:
                targets |= {primary}
            if source_targets is not None:
                targets &= source_targets
            pending = (
                "primary" in selected
                and primary is None
                and (source_targets is None or PENDING_PRIMARY in source_targets)
            )
            pinned = replace(o, event=event, target_ids=targets, primary_target_pending=pending)
            self._target_pins[o.id] = pinned
            return pinned
        if binding_phase(o) is BindingPhase.PRIMARY_PENDING and (
            primary is not None or "primary" not in selected
        ):
            targets = present(o.target_ids) | (
                {primary} if primary is not None and "primary" in selected else set()
            )
            pinned = replace(o, event=event, target_ids=targets, primary_target_pending=False)
            self._target_pins[o.id] = pinned
            return pinned
        if remembered is not None:
            self._target_pins[o.id] = o
        return o

    async def _deliver_pass(self) -> None:
        finished: set[str] = set()
        kept: dict[str, Obligation] = {}
        told: list[tuple[Obligation, bool]] = []  # finished advice/context, sent (else dropped)
        accepted: list[tuple[Obligation, str]] = []
        history: list[SentAlert] = []
        copies = False  # the webhook copies changed

        try:
            for o, held in self._writer.pending():
                if self._waits(o):
                    continue
                v = self._held_ledger if held else self._ledger
                if o.event.kind is EventKind.ARRIVAL_PROMPT:
                    await self._deliver_arrival_question(o, v)
                    continue
                pinned = self._pin_targets(o, v)
                staged = self._queue.stage(pinned, held)
                copies |= staged
                if pinned != o:
                    o = pinned
                    self._writer.settle(o, o, False)
                    # Persist the audience before a request can disclose the alert to a recipient.
                    self._record_delivery(
                        finished,
                        {**kept, o.id: o},
                        told,
                        copies,
                        accepted=accepted,
                        history=history,
                    )
                    finished.clear()
                    kept.clear()
                    told.clear()
                    accepted.clear()
                    history.clear()
                    copies = False
                # a fresh clock per message: a slow send must not leave the next one judged early
                destination = self._destination(o.event.profile_id, o.event.kind)
                now = self._clock.now()
                r: Obligation | None
                if (
                    not o.primary_suppressed
                    and self._route(o.event.profile_id, o.event.kind) is None
                    and any(self._park_primary_pin(d) for d in (o.target_ids or ()))
                    and revalidate(o, v, now) is not DeliveryVerdict.DROP
                ):
                    r, sent = o, False
                else:

                    def still_due(obligation: Obligation = o) -> bool:
                        current = next(
                            (
                                (p, held)
                                for p, held in self._writer.pending()
                                if p.id == obligation.id
                            ),
                            None,
                        )
                        if (
                            current is None
                            or current[0].event != obligation.event
                            or self._waits(current[0])
                        ):
                            return False
                        pending, held = current
                        return (
                            primary_delivery_verdict(
                                pending,
                                self._held_ledger if held else self._ledger,
                                self.now(),
                                self._destination(pending.event.profile_id, pending.event.kind),
                                self._writer.audience_written(pending),
                            )
                            is DeliveryVerdict.SEND
                        )

                    if still_due() and await self._prepare_alternative(o, v, still_due):
                        current = next(
                            (
                                (pending, held)
                                for pending, held in self._writer.pending()
                                if pending.id == o.id
                            ),
                            None,
                        )
                        if current is None:
                            continue
                        o, held = current
                        if self._waits(o):
                            continue
                        v = self._held_ledger if held else self._ledger
                        now = self.now()
                        destination = self._destination(o.event.profile_id, o.event.kind)

                    def remember(
                        event: AlertEvent,
                        obligation: Obligation = o,
                        receiver: str | None = destination,
                    ) -> None:
                        # The legacy destination also covers stdout and replays.
                        if receiver != LEGACY_PRIMARY and (
                            row := self._history_row(obligation, event)
                        ):
                            history.append(row)

                    self._primary_in_flight = o
                    self._in_flight_opted_out = False
                    try:
                        r, sent = await deliver(
                            o,
                            v,
                            self._notifier,
                            now,
                            destination,
                            audience_written=self._writer.audience_written(o),
                            on_accepted=remember,
                            send=partial(self._send_to, destination=destination),
                        )
                    finally:
                        self._primary_in_flight = None
                if sent and o.event.kind is EventKind.CANNOT_SEE_TRAIN and o.occurrence is not None:
                    self._memory.told_blind.add(okey(o.occurrence))  # Q5: told, so recovery is too
                adoption_accepted = sent and adoption_correction(o) is not None
                if (
                    sent
                    and destination is not None
                    and (
                        o.event.kind in (EventKind.DISRUPTION, EventKind.DISRUPTION_CLEARED)
                        or adoption_accepted
                        or self._checked_advice(o)
                    )
                ):
                    accepted.append((o, destination))
                if r is None and not sent and self._checked_advice(o):
                    copy = self._queue.copies.get(event_id(o.id))
                    if copy is not None and copy.target_ids:
                        r = o  # only the queued destination may receive this advice
                if r is not None:
                    r = self._queue.after_send(r)
                if r is None and o.event.kind in (
                    EventKind.LEAVE_NOW,
                    EventKind.DISRUPTION,
                    EventKind.DISRUPTION_CLEARED,
                ):
                    told.append((o, sent))
                if not self._writer.settle(o, r, sent):
                    if r is None:
                        finished.add(o.id)
                    elif r != o:
                        kept[o.id] = r
                if adoption_accepted or history:
                    self._record_delivery(
                        finished, kept, told, copies, accepted=accepted, history=history
                    )
                    finished.clear()
                    kept.clear()
                    told.clear()
                    accepted.clear()
                    history.clear()
                    copies = False
        finally:  # each acknowledged send is recorded, also when shutdown cancels the pass
            self._record_delivery(finished, kept, told, copies, accepted=accepted, history=history)

    async def _deliver_arrival_question(self, o: Obligation, ledger: LiveLedger) -> None:
        target = self._arrival_for(o.event.profile_id)
        verdict = primary_delivery_verdict(
            o, ledger, self._clock.now(), target, self._writer.audience_written(o)
        )
        if verdict is DeliveryVerdict.DROP:
            self._record_delivery({o.id}, {}, ())
        if verdict is not DeliveryVerdict.SEND or target is None:
            return
        event = ledger.current(o)
        if event is None:
            self._record_delivery({o.id}, {}, ())
            return
        # The phone cannot deduplicate a send after a lost response. Reserve the only attempt
        # before contacting the phone, so a restart cannot send a second question.
        st = self._writer.st
        if not self._writer.commit_strict(
            replace(st, obligations=tuple(x for x in st.obligations if x.id != o.id))
        ):
            return
        try:
            sent = await self._send_to(event, target)
        except NotificationPaused:
            # The adapter did not start a send. It is safe to make the question pending again.
            st = self._writer.st
            self._writer.commit_strict(replace(st, obligations=(*st.obligations, o)))
            return
        if sent:
            self._record_delivery(set(), {}, (), accepted=((o, target),))

    def _record_delivery(
        self,
        finished: set[str],
        kept: Mapping[str, Obligation],
        told: Sequence[tuple[Obligation, bool]],
        copies: bool = False,
        *,
        accepted: Sequence[tuple[Obligation, str]] = (),
        history: Sequence[SentAlert] = (),
    ) -> None:
        if not (finished or kept or told or copies or accepted or history):
            return

        # Failed writes replay this outcome after the caller resumes and changes its accumulators.
        finished, kept, told, accepted = set(finished), dict(kept), tuple(told), tuple(accepted)
        history = tuple(history)
        receipt_time = self._clock.now()
        marks = set(self._queue.copied)  # written too: a phone send in flight is not in `kept` yet

        def outcome(st: PersistedState) -> PersistedState:
            # look-ahead messages live in their ledger too, so a delivered one counts as told
            ledgers = {
                k: replace(v, pending=_survivors(v.pending, finished, kept, marks))
                for k, v in st.lookahead.items()
            }
            st = _advice_told(st, told, accepted)
            st = disruptions_told(st, told)
            st = disruptions_received(st, accepted)
            for obligation, target in accepted:
                if obligation.event.kind is not EventKind.ARRIVAL_PROMPT:
                    continue
                facts = alert_facts(obligation.event)
                record = st.journey_records.get(facts.arrival_record)
                prompt = None if record is None else record.prompt
                if (
                    record is not None
                    and prompt is not None
                    and not prompt.closed
                    and record.revision == facts.arrival_revision
                    and (prompt.id, prompt.recipient) == (facts.prompt_id, target)
                ):
                    st = replace(
                        st,
                        journey_records={
                            **st.journey_records,
                            facts.arrival_record: replace(
                                record, prompt=replace(prompt, delivered=True)
                            ),
                        },
                    )
            ledgers = lookahead_received(ledgers, accepted)
            obligations = _survivors(st.obligations, finished, kept, marks)
            st = replace(st, obligations=obligations, lookahead=ledgers)
            if history:
                st = replace(
                    st, alert_history=_retained_alerts((*st.alert_history, *history), receipt_time)
                )
            if any(
                o.occurrence is not None and o.event.kind is not EventKind.LEAVE_NOW
                for o, _ in accepted
            ):
                return self._receipt_followups(st, receipt_time)
            return st

        st = self._archived(outcome(self._writer.st), self._clock.now())
        self._writer.commit_delivery(st, outcome, finished)
        if self._writer.store_ok:
            self._target_pins.clear()

    def _receipt_followups(self, st: PersistedState, now: datetime) -> PersistedState:
        """A late accepted start can owe its own clearance, even after the phone's clear ended."""
        occurrences, obligations = dict(st.occurrences), list(st.obligations)
        for key, occurrence in tuple(occurrences.items()):
            context = occurrence_ctx(st, occurrence, now)
            if context is None:
                continue
            events = tuple(
                e
                for e in notice_events(occurrence, context)
                if e.kind is EventKind.DISRUPTION_CLEARED
            )
            if events:
                updated, owed = self._record(occurrence, events, now, False, occurrences)
                occurrences[key] = updated
                obligations.extend(owed)
        return replace(st, occurrences=occurrences, obligations=tuple(obligations))

    def _disruption_audience(self, profile: Profile) -> frozenset[str]:
        settings = profile.alerts
        kind = EventKind.DISRUPTION
        selected = channels_for(
            settings, kind, primary_enabled=self._primary_enabled(settings, profile.id, kind)
        )
        primary = self._destination(profile.id, kind)
        return frozenset(
            () if "primary" not in selected else (primary or PENDING_PRIMARY,)
        ) | frozenset(
            destination_id(self._queue.port, u)
            for u in (() if self._queue.port is None else self._queue.port.urls)
            if self._queue.port is not None and self._queue.port.channels[u] in selected
        )

    def _track_key_rejection(self, error: PollFailure | None, who: str, now: datetime) -> None:
        """`key_rejected` once per outage and again when each window opens while it lasts."""
        rejected = self.key_rejected
        if self._auth.observe(error, who):
            message = (
                "your NS key was rejected. Use the primary key of the NS-App product. "
                "See https://github.com/rhnfzl/train-commute-companion/blob/main/docs/ns-api-key.md"
            )
            if not rejected:
                log.error("%s", message)
            self._app_warning(EventKind.KEY_REJECTED, message, now, who)

    # --- polling ---

    def _create_occurrences(self, now: datetime) -> None:
        st = self._writer.st
        cfg = st.config
        plans = tuple(st.travel_plans.values())
        if cfg is None and not plans:
            return

        def first(p: Profile, d: Direction, commute_day: date) -> time | None:
            # each occurrence's window from the baseline in force on its own service date
            sig = signature_for(self._writer.st, p, d, service_date(p, d, commute_day))
            return sig.legs[0].departure if sig is not None else None

        occs = dict(st.occurrences)
        active = Config(
            cfg.revision if cfg else 0,
            tuple(
                p
                for p in (cfg.profiles if cfg else ())
                if p.home_station != p.work_station and p.id not in self._excluded_profiles()
            ),
        )
        snaps = dict(st.config_snapshots)
        for sch in schedules_active(active, {}, now, first):
            k = okey(sch.key)
            if k not in occs:
                hist = st.baselines.get(direction_key(sch.key.profile_id, sch.key.direction))
                profile = find_profile(cfg, sch.key.profile_id)
                if profile is not None and plan_suppresses(sch, profile, plans):
                    continue
                v = (
                    baseline_on(hist, profile, sch.key.direction, sch.key.service_date)
                    if hist is not None and profile is not None
                    else None
                )
                fresh = fresh_state(sch.key, active.revision, v.version if v else None)
                own = v.signature if v else None
                occs[k] = replace(
                    fresh,
                    baseline_signature=own,
                    baseline_frozen=True,
                    alert_keys=self._writer.marks_of(k),  # told while the store was down (r22)
                )
        for plan, sch in active_travel_schedules(plans, now):
            key = okey(sch.key)
            if key not in occs:
                rev = -plan.revision
                snaps.setdefault(rev, Config(rev, (plan.profile,)))
                occs[key] = replace(
                    fresh_state(sch.key, rev, None),
                    baseline_frozen=True,
                    alert_keys=self._writer.marks_of(key),
                )
        self._writer.propose(replace(st, occurrences=occs, config_snapshots=snaps))

    async def poll_once(self) -> None:
        await self._refresh_destinations()
        self._create_occurrences(self._clock.now())
        await self._poll_occurrences()
        await self._deliver()
        self._refresh_vehicles_soon()
        self._refresh_weather_soon()
        self._refresh_digest_soon()
        self._recovery.refresh_soon()
        if (
            self._send_partner_eta is not None
            and self.config is not None
            and any(p.alerts.partner_eta and p.alerts.partner_phone for p in self.config.profiles)
        ):
            self._partner_refresh.request()

    async def partner_eta_once(self) -> None:
        send = self._send_partner_eta
        if send is None:
            return
        for key in tuple(self._writer.st.occurrences):
            st = self._writer.st
            state = st.occurrences.get(key)
            if state is None or state.key.direction is not Direction.RETURN:
                continue
            pid, day = state.key.profile_id, state.key.service_date
            profile = find_profile(st.config, pid)
            ctx = self._ctx(state, self.now())
            if (
                profile is None
                or pid in self._excluded_profiles()
                or not profile.alerts.partner_eta
                or not (partner := profile.alerts.partner_phone)
                or key in st.partner_eta_days
                or ctx is None
                or ctx.profile.home_station != profile.home_station
                or self._ledger.in_quiet_hours(pid, ctx.now)
            ):
                continue
            commute_day = commute_day_for(ctx.profile, Direction.RETURN, day)
            if not profile.commutes_on(commute_day) or profile.paused_on(day):
                continue
            boards = tuple(
                board
                for board in self._memory.boards.get(key, ())
                if timedelta() <= to_utc(ctx.now) - to_utc(board.fetched_at) < FRESH_FOR
            )
            if not boards:
                continue
            observation = occurrence_view(state, ctx, boards)
            if not (message := partner_text(ctx, state, observation)):
                continue
            expires = min(
                to_utc(present(observation.legs[-1].arrival)),
                min(to_utc(board.fetched_at) for board in boards) + FRESH_FOR,
            )
            # A lost push receipt can otherwise repeat a private message after restart.
            if not self._writer.commit_strict(
                replace(st, partner_eta_days={**st.partner_eta_days, key: day})
            ):
                continue

            def allowed(
                profile: Profile = profile,
                key: str = key,
                expires: datetime = expires,
                partner: str = partner,
                message: str = message,
            ) -> bool:
                current = self._writer.st
                now = self.now()
                p = find_profile(current.config, profile.id)
                s = current.occurrences.get(key)
                if (
                    p is None
                    or s is None
                    or profile.id in self._excluded_profiles()
                    or not p.alerts.partner_eta
                    or p.alerts.partner_phone != partner
                    or not same_route(profile, p)
                    or not p.commutes_on(commute_day_for(p, Direction.RETURN, s.key.service_date))
                    or p.paused_on(s.key.service_date)
                    or to_utc(now) >= expires
                    or self._ledger.in_quiet_hours(p.id, now)
                ):
                    return False
                context = occurrence_ctx(current, s, now)
                if context is None or context.profile.home_station != p.home_station:
                    return False
                fresh = tuple(
                    board
                    for board in self._memory.boards.get(key, ())
                    if timedelta() <= to_utc(now) - to_utc(board.fetched_at) < FRESH_FOR
                )
                return (
                    bool(fresh)
                    and partner_text(context, s, occurrence_view(s, context, fresh)) == message
                )

            await send(partner, message, allowed)

    async def _poll_occurrences(self) -> None:
        for k in sorted(self._writer.st.occurrences):
            try:
                await self._poll_occurrence(k)
            except Exception:  # one failing occurrence must not starve the others (rule 12)
                log.exception("poll of %s failed", k)
        await self._poll_active_disruptions()

    def _disruption_context(self, state: OccurrenceState, now: datetime) -> Ctx | None:
        context = self._ctx(state, now)
        current = routing_profile(self._writer.st, state.key.profile_id, state.route_revision)
        if context is None or current is None or current.paused_on(state.key.service_date):
            return None
        if (
            current.travel_plan
            and context.schedule.pick == "on_leave"
            and not (state.lock or state.retained or state.travelling)
        ):
            return None
        return context if context_enabled(state, context) else None

    async def _poll_active_disruptions(self) -> None:
        if not self._writer.store_ok:
            return  # an auxiliary proposal must not replace an unwritten train safety decision
        now = self._clock.now()
        if not any(
            self._disruption_context(s, now) is not None
            for s in self._writer.st.occurrences.values()
        ):
            return
        feed = await self._fetch_active_disruptions()
        if not self._writer.store_ok:
            return
        changes: dict[str, tuple[OccurrenceState, Sequence[AlertEvent]]] = {}
        for key, state in self._writer.st.occurrences.items():
            context = self._disruption_context(state, self._clock.now())
            if context is None:
                continue
            transition = update_disruptions(
                state,
                context,
                feed,
                self._memory.boards.get(key, ()),
                audience=self._disruption_audience(context.profile),
            )
            changes[key] = (transition.state, transition.events)
        self._apply(changes)

    async def _fetch_active_disruptions(self) -> ActiveDisruptions:
        got = await self._gate.listing(self._provider.active_disruptions, "active disruptions")
        now = self._clock.now()
        if isinstance(got, ActiveDisruptions):
            self._active_feed = (now, got)
            return got
        if got == "auth" and self._writer.store_ok:
            self._track_key_rejection("auth", "active disruptions", now)
        return ActiveDisruptions((), "unknown")

    async def _poll_occurrence(self, k: str) -> None:
        s = self._writer.st.occurrences.get(k)
        now = self._clock.now()
        ctx = None if s is None else self._ctx(s, now)
        if s is None or ctx is None or is_resolved(s):
            return
        followed = s.lock is not None or bool(s.retained)
        if not followed and to_utc(now) >= to_utc(ctx.schedule.window_end):
            t = on_tick(s, ctx)
            self._apply({k: (t.state, t.events)})
            return  # the window only selects the first train (rule 19)
        if not followed and not s.travelling and to_utc(now) < to_utc(ctx.schedule.window_start):
            return  # a minimum stay has not ended: no poll is spent yet
        if (
            ctx.profile.travel_plan
            and ctx.schedule.pick == "on_leave"
            and not (followed or s.travelling)
        ):
            return  # a next-day/on-leave plan can be in the view all day waiting for the tap
        request = OccurrenceRequest.capture(s)
        end = ctx.schedule.window_end
        asked = _lock_trains(s)  # Q5: a poll counts toward a gap only for the lock it asked for
        deadline = to_utc(now) + POLL_DEADLINE  # one hard deadline for every request (7.1)
        got = await self._gate.all_trips(queries_needed(s, ctx), True, end, deadline)
        error = got if isinstance(got, str) else None
        answers = () if isinstance(got, str) else got
        earlier_error: PollFailure | None = None
        if error is None and not (
            s.selected_recovery is not None and s.selected_recovery.status == "active"
        ):
            q = arrival_follow_query(s, ctx, answers)
            if (
                q is None
                and not quiet_watch(s, ctx)
                and s.boarding_station is None
                and (usual := origin_answer(answers, ctx, s)) is not None
            ):
                q = advice_query(s, ctx, usual, usual_arrival(s, ctx, usual))
            # An optional earlier search cannot erase observations from the main poll.
            extra = None if q is None else await self._gate.trips(q, True, end, deadline)
            if isinstance(extra, str):
                earlier_error = extra
            elif extra is not None:
                answers = (*answers, extra)
        now = self._clock.now()
        s = self._writer.st.occurrences.get(k)
        ctx = None if s is None else self._ctx(s, now)
        if s is None or ctx is None:
            return
        if earlier_error == "auth":
            # 7.11: a rejected key on the earlier search is reported like any other, loudly;
            # the main answers still count as observations
            error = "auth"
        elif earlier_error is not None:
            log.warning("earlier-train search for %s failed (%s)", k, earlier_error)
        self._track_key_rejection(error, k, now)
        current = request.phase_for(s) is ResultPhase.CURRENT
        if not current and s.route_revision != request.route_revision:
            return  # a new plan can reuse the key while watching different trains
        poll = PollAnswers(answers, (PollRecord(now, error is None, error),), request.generation)
        t = on_poll(s, ctx, poll)
        st, events = t.state, list(t.events)
        if current:  # a choice since the poll started makes the answer stale
            st, events = self._judge_poll(k, s.lock is None, st, events, ctx, poll)
        context = self._disruption_context(st, now)
        if context is not None:
            events += notice_events(st, context)
        self._apply({k: (st, events)}, polled=current and bool(answers))
        self._memory.polled[k] = (now, asked)

    def _judge_poll(
        self,
        k: str,
        unlocked: bool,
        st: OccurrenceState,
        events: list[AlertEvent],
        ctx: Ctx,
        poll: PollAnswers,
    ) -> tuple[OccurrenceState, list[AlertEvent]]:
        answers = poll.answers
        # the whole poll's evidence for the watchdog, the auto lock and advice (6.2)
        merged = origin_answer(answers, ctx, st)
        usual = st.boarding_station is None  # an other station has no usual train or advice
        if merged is not None and unlocked and usual:
            self._remember_usual(k, ctx, merged)
        tick = on_tick(st, ctx, merged)
        st, events = tick.state, [*events, *tick.events]
        quiet = quiet_watch(st, ctx)  # Q9: check-in and advice wait for the active point
        if st.lock is not None and not st.all_good_evaluated and not quiet:
            good = all_good(st, poll, ctx)  # judged once, at the first poll with a lock
            st = replace(st, all_good_evaluated=True)
            events += [good] if good else []
        if merged is not None and not quiet and usual:
            # no reference: an absent or broken usual still makes waiting bad (7.6)
            arrival = usual_arrival(st, ctx, merged)
            record, more = advise(st, ctx, merged, arrival)
            if ctx.signature is None and arrival is not None:  # never a relock's arrival
                record = replace(record, usual_arrival=arrival)
            st, events = replace(st, advice=record), [*events, *more]
        if answers:
            self._navigation_answers.pop(k, None)
            self._remember(k, st, answers)
            self._memory.boards[k] = answers
            self._memory.option_boards.pop(k, None)
        return st, events

    def _remember_usual(self, k: str, ctx: Ctx, merged: Pool) -> None:
        """Before a lock: what the poll shows of every usual leg (rules 13, 20), each as its
        current copy, so the watchdog judges it on the same terms as a locked leg, never on
        invented timing. A window day has no usual train to watch."""
        if ctx.schedule.mode == "window":
            return
        p, d, first = ctx.profile, ctx.direction, ctx.schedule.first_departure
        old = self._memory.before.get(k, ())
        c = usual_connection(merged, p.origin(d), first, p.journey(d).transfers, ctx.signature)
        none = Provenance.MISSING
        if c is None:
            train = TrainId(ctx.schedule.key.service_date, "", first)
            seen = old[0].last_seen_at if old else None
            missing = WatchedLeg(train, first, False, Observation.MISSING, none, none, seen)
            self._memory.before[k] = (missing,)
            return
        out = []
        for i, g in enumerate(c.legs):
            ob = find_leg(merged, g.train, g.board.code)[1]
            run = current_run(evidence(merged), g.train, g.board.code, g.alight.code)
            b = g.board if run is None else run[1].leg.board
            dep = b.departure.provenance if b.departure else none
            if ob is Observation.SEEN and run is not None:
                seen = run[0]
            else:
                seen = old[i].last_seen_at if i < len(old) else None
            at = first if i == 0 else g.train.planned_departure
            out.append(WatchedLeg(g.train, at, False, ob, dep, dep, seen))
        self._memory.before[k] = tuple(out)

    def _remember(self, k: str, s: OccurrenceState, answers: Sequence[ProviderAnswer]) -> None:
        pool = merged_pool(answers)
        seen = self._memory.seen.setdefault(k, {})
        for j in (*((s.lock,) if s.lock else ()), *s.retained):
            for x in j.legs:
                leg, ob = find_leg(pool, x.train, x.board_station)
                old = seen.get(x.train)
                dep = arr = Provenance.MISSING
                # the current copy of the found train (6.2), never the first copy met
                run = None
                if leg is not None:
                    run = current_run(answers, leg.train, x.board_station, x.intended_alight)
                if run is not None:
                    g = run[1].leg
                    dep = g.board.departure.provenance if g.board.departure else dep
                    # after a cut short the user rides to the last served stop, `alight_stop`
                    stop = next((st for st in g.stops if st.code == x.alight_stop), g.alight)
                    arr = stop.arrival.provenance if stop.arrival else arr
                # an uncertain or missing identity never refreshes it (rules 12, 13, 6.1)
                last = (
                    run[0]
                    if ob is Observation.SEEN and run is not None
                    else (old.last_seen_at if old else None)
                )
                seen[x.train] = WatchedLeg(
                    x.train, x.train.planned_departure, False, ob, dep, arr, last
                )

    # --- the watchdog (rule 12) ---

    def _watched(self, k: str, s: OccurrenceState, ctx: Ctx, now: datetime) -> list[WatchedLeg]:
        seen = self._memory.seen.get(k, {})
        out = []
        main = (s.lock,) if s.lock and s.direction_state is not DirectionState.DONE else ()
        # a guess at an other station is no train the user was shown to take: not watched
        main = () if unproven_station(s) else main
        for j in (*main, *(r for r in s.retained if not guess(r))):
            for x in j.legs:
                if x.state in (LegState.CANCELLED, LegState.RELOCKED, LegState.MISSED):
                    continue  # a missed train is not watched (Q2)
                w = x.watch_until
                watched = x.state is LegState.DONE and (w is None or to_utc(now) < to_utc(w))
                if x.state is LegState.DONE and not watched:
                    continue
                gone = to_utc(now) >= to_utc(x.train.planned_departure)  # may be on it (rule 7)
                riding = watched or x.state is LegState.RIDING or j in s.retained or gone
                base = seen.get(x.train) or WatchedLeg(
                    x.train, x.train.planned_departure, False, Observation.SEEN,
                    Provenance.REPORTED, Provenance.REPORTED, None,
                )  # fmt: skip
                out.append(replace(base, riding_or_watched=riding))
        if s.lock is not None or s.retained or ctx.schedule.pick == "on_leave":
            return out  # on_leave follows no train before leaving: none is watched
        if k in self._memory.before:  # before a lock (rule 13)
            head, *onward = self._memory.before[k]  # any usual leg (rule 13)
            out += [replace(head, departure=ctx.schedule.first_departure), *onward]
        else:  # never answered yet: by board age only
            first = ctx.schedule.first_departure
            last_ok = board_health(s.poll_records, now).last_ok_at
            ok = Provenance.REPORTED
            usual = TrainId(s.key.service_date, "", first)
            out.append(WatchedLeg(usual, first, False, Observation.SEEN, ok, ok, last_ok))
        return out

    def _health_events(
        self, k: str, s: OccurrenceState, ctx: Ctx, now: datetime
    ) -> list[AlertEvent]:
        legs = self._watched(k, s, ctx, now)
        health = board_health(s.poll_records, now)
        language = ctx.profile.alerts.language
        blind, reason = blindness(legs, health, now, language)
        name = display_name(ctx.profile.name)
        out = []

        def event(kind: EventKind, body: str, tag: str) -> AlertEvent:
            sev = severity(
                kind,
                minutes_to_departure=None,
                breaks_transfer=False,
                past_latest_arrival=False,
                is_tomorrow=False,
            )
            return AlertEvent(
                profile_id=ctx.profile.id,
                profile_name=ctx.profile.name,
                direction=ctx.direction,
                service_date=s.key.service_date,
                leg_index=None,
                kind=kind,
                severity=sev,
                train=None,
                text=f"{name}: {body}",
                key=f"{kind.value}:{k}:{tag}",
                created_at=now,
            )

        blind = blind and not quiet_watch(s, ctx)  # Q9: an episode starts at the active point
        immediate = blind and board_blind(health) is not None
        change = self._memory.observe_blind(
            k, blind, now, lock=_lock_trains(s), immediate=immediate
        )
        if change.transition is EpisodeTransition.ENTERED:
            text = message("health.blind", language, reason=reason)
            out.append(event(EventKind.CANNOT_SEE_TRAIN, text, now.isoformat()))
        elif change.transition is EpisodeTransition.EXITED:
            since = present(change.since)
            text = message("health.recovered", language)
            out.append(event(EventKind.CAN_SEE_TRAIN_AGAIN, text, since.isoformat()))
        zone = timedelta(minutes=30)
        near = any(
            x.riding_or_watched or timedelta(0) <= to_utc(x.departure) - to_utc(now) <= zone
            for x in legs
        )
        unavailable = offline(health, near)
        wanted = unavailable if s.poll_records else unavailable and k in self._memory.offline
        if self._memory.observe_offline(k, wanted) is EpisodeTransition.ENTERED:
            out.append(
                event(EventKind.OFFLINE, message("health.offline", language), now.isoformat())
            )
        return out

    async def watchdog_once(self) -> None:
        await self._refresh_destinations()
        now = self._clock.now()
        self._writer.retry()  # the waiting changes, written again (rule 22)
        changes: dict[str, tuple[OccurrenceState, Sequence[AlertEvent]]] = {}
        for k, s in self._writer.st.occurrences.items():
            ctx = self._ctx(s, now)
            if ctx is None or s.not_travelling:
                continue
            t = on_tick(s, ctx)
            events = list(t.events)
            if not is_resolved(t.state):
                events += self._health_events(k, t.state, ctx, now)
                reminder = self._ledger.departure_reminder(t.state)
                if reminder is not None and not is_sent(t.state.alert_keys, reminder.key):
                    events.append(reminder)
            if t.state != s or events:
                changes[k] = (t.state, events)
        before = self._writer.st
        # a window closing is itself no change
        self._writer.propose(self._archived(self._writer.st, now))
        if changes:
            self._apply(changes, kind=Change.TICK)
        elif self._writer.st != before or any(
            to_utc(now) - to_utc(row.created_at) >= _HISTORY_AGE for row in before.alert_history
        ):
            self._writer.commit(self._writer.st, Change.TICK)
        self._commute_recaps(now)
        if any(
            self._wake_for(slot.key[0]) is not None for slot in wake_slots(self._writer.st, now)
        ):
            self._wake_refresh.request()
        await self._deliver()

    async def wake_once(self) -> None:
        await self._refresh_destinations()
        st = self._writer.st
        if self._writer.waiting:
            return
        now = self._clock.now()
        slots = [
            (slot, recipient)
            for slot in wake_slots(st, now)
            if slot.context.profile.id not in self._excluded_profiles()
            and "primary" in channels_for(slot.context.profile.alerts, EventKind.WAKE_ALARM)
            and (recipient := self._wake_for(slot.key[0])) is not None
        ]
        recipients = {slot.sample_key: recipient for slot, recipient in slots}
        keys = {
            k for k, recipient in recipients.items() if self._wake_recipients.get(k) == recipient
        }
        self._wake_recipients = recipients
        self._wake_attempts = {k: v for k, v in self._wake_attempts.items() if k in keys}
        self._wake_evidence = {k: v for k, v in self._wake_evidence.items() if k in keys}
        for slot, recipient in slots:
            key = slot.sample_key
            current = partial(self._wake_current, recipient, key)
            if not await self._can_wake(key.profile_id, current):
                continue
            now = self._clock.now()
            last = self._wake_attempts.get(key)
            if last is None or to_utc(now) - to_utc(last) >= WAKE_CHECK_INTERVAL:
                self._wake_attempts[key] = now
                observed = await self._probe_wake(slot, now, current)
                if not current():
                    self._wake_evidence.pop(key, None)
                    continue
                sample = (
                    None
                    if observed is None
                    else observe_wake(
                        self._wake_evidence.get(key), observed.candidate, observed.checked_at
                    )
                )
                if sample is None:
                    self._wake_evidence.pop(key, None)
                else:
                    self._wake_evidence[key] = sample
            sample = self._wake_evidence.get(key)
            if sample is None or not sample.ready(self._clock.now()):
                continue
            async with self._sending:
                if not (
                    await self._can_wake(key.profile_id, current)
                    and sample.ready(self._clock.now())
                ):
                    continue
                await self._send_wake(slot, sample.candidate, recipient)

    async def _can_wake(self, profile_id: str, current: Callable[[], bool]) -> bool:
        route = self._route(profile_id, EventKind.WAKE_ALARM)
        ready = self._wake_ready if route is None else route.wake_ready
        return current() and (ready is None or await ready()) and current()

    def _wake_current(
        self,
        recipient: str,
        key: WakeSampleKey,
    ) -> bool:
        st = self._writer.st
        now = self._clock.now()
        return (
            self._wake_for(key.profile_id) == recipient
            and key.profile_id not in self._excluded_profiles()
            and not self._writer.waiting
            and not self._ledger.in_quiet_hours(key.profile_id, now)
            and any(
                slot.sample_key == key
                and "primary" in channels_for(slot.context.profile.alerts, EventKind.WAKE_ALARM)
                for slot in wake_slots(st, now)
            )
        )

    async def _probe_wake(
        self, slot: WakeSlot, now: datetime, current: Callable[[], bool]
    ) -> WakeEvidence | None:
        ctx = slot.context
        key = slot.sample_key
        end = to_utc(now) + POLL_DEADLINE
        usual = await self._gate.trips(key.usual, False, None, end)
        if (
            isinstance(usual, str)
            or usual_problem(ctx, usual) is None
            or not await self._can_wake(key.profile_id, current)
        ):
            return None
        start = max(
            key.start,
            to_utc(now) + timedelta(minutes=key.buffer_min),
        )
        earlier = await self._gate.trips(
            replace(key.usual, at=start.astimezone(TZ)),
            False,
            None,
            end,
        )
        if isinstance(earlier, str):
            return None
        candidate = earlier_wake(
            replace(ctx, now=self._clock.now()), usual, earlier, slot.normal_wake
        )
        return (
            None
            if candidate is None
            else WakeEvidence(candidate, min(usual.fetched_at, earlier.fetched_at, key=to_utc))
        )

    async def _send_wake(self, slot: WakeSlot, candidate: WakeCandidate, recipient: str) -> None:
        pid, day = slot.key
        st = self._writer.st
        # Reserve the one critical alert before delivery. A lost receipt cannot ring twice.
        if not self._writer.commit_strict(
            replace(st, wake_alarm_dates={**st.wake_alarm_dates, pid: day})
        ):
            return
        ctx = replace(slot.context, now=self._clock.now())
        body = phrase(
            "wake.now", time=hhmm(candidate.departure), reason=phrase(f"wake.{candidate.reason}")
        )
        event = make_event(ctx, EventKind.WAKE_ALARM, Severity.LOUD, body, candidate.trains[0])
        try:
            await self._send_to(event, recipient)
        except NotificationPaused:

            def rollback(current: PersistedState) -> PersistedState:
                wakes = dict(current.wake_alarm_dates)
                if wakes.get(pid) != day:
                    return current
                wakes.pop(pid)
                if pid in st.wake_alarm_dates:
                    wakes[pid] = st.wake_alarm_dates[pid]
                return replace(current, wake_alarm_dates=wakes)

            self._writer.commit_delivery(rollback(self._writer.st), rollback, set())
        else:
            self._wake_evidence.pop(slot.sample_key, None)

    def _recovery_notice(
        self,
        stored: PersistedState,
        state: OccurrenceState,
        old: SelectedRecovery | None,
        selected: SelectedRecovery,
    ) -> PersistedState:
        if selected.status != "active":
            return stored
        key = okey(state.key)
        record = stored.journey_records.get(key)
        if record is not None and record.prompt is not None and not record.prompt.closed:
            stored = replace(
                stored,
                journey_records={
                    **stored.journey_records,
                    key: replace(record, prompt=replace(record.prompt, closed=True)),
                },
            )
        context = self._ctx(state, self._clock.now())
        if context is None:
            return stored
        navigation = (
            self._navigation_event(state, context)
            if old is None or (old.id, old.index) != (selected.id, selected.index)
            else None
        )
        events = [] if navigation is None else [navigation]
        changed = old is None or (old.monitoring_issue, old.revision) != (
            selected.monitoring_issue,
            selected.revision,
        )
        if changed and (
            selected.monitoring_issue != "current"
            or (old is not None and old.monitoring_issue != "current")
        ):
            kind = (
                EventKind.RECOVERY_UPDATE
                if selected.monitoring_issue == "changed"
                else EventKind.RECOVERY_MONITORING
            )
            text = (
                selected.monitoring_error
                or "NS recovery monitoring is current again. "
                "Progress still needs your confirmations."
            )
            events.append(
                make_event(
                    context,
                    kind,
                    Severity.SILENT if selected.monitoring_issue == "current" else Severity.LOUD,
                    text,
                    key_facts=f"recovery:{selected.id}:{selected.revision}:{selected.monitoring_issue}:{selected.monitoring_revision}",
                    stated=AlertFacts(
                        recovery_selection=selected.id,
                        recovery_revision=selected.revision,
                        recovery_issue=f"{selected.monitoring_issue}:{selected.monitoring_revision}",
                    ),
                )
            )
        recorded, obligations = self._record(state, events, context.now, False, stored.occurrences)
        return replace(
            stored,
            occurrences={**stored.occurrences, okey(state.key): recorded},
            obligations=(*stored.obligations, *obligations),
        )

    def arrival_records(self) -> tuple[JourneyRecord, ...]:
        """Saved destinations and explicit arrivals, including archived occurrences."""
        return tuple(
            sorted(
                self._writer.st.journey_records.values(),
                key=lambda record: (
                    record.key.service_date,
                    record.key.profile_id,
                    record.key.direction.value,
                ),
                reverse=True,
            )
        )

    async def answer_arrival_prompt(
        self, prompt_id: str, answer: str, recipient: str
    ) -> JourneyRecord | Refused:
        await self._refresh_destinations()
        st = self._writer.st
        for k, record in st.journey_records.items():
            prompt = record.prompt
            if prompt is None or prompt.id != prompt_id:
                continue
            profile = routing_profile(st, record.key.profile_id, record.route_revision)
            if (
                not prompt.delivered
                or prompt.closed
                or record.arrived_at is not None
                or profile is None
                or not arrival_prompt_enabled(profile.alerts)
                or prompt.recipient != recipient
                or self._arrival_for(record.key.profile_id) != recipient
                or to_utc(self._clock.now()) >= to_utc(prompt.expires_at)
            ):
                break
            if answer == "yes":
                return await self.confirm_arrival(
                    record.key,
                    record.destination,
                    prompt.at,
                    expected_revision=record.revision,
                    action_id=f"arrival-prompt:{prompt.id}",
                )
            if answer == "other":
                updated = replace(record, prompt=replace(prompt, closed=True))
                if self._writer.commit_strict(
                    replace(st, journey_records={**st.journey_records, k: updated})
                ):
                    return updated
                return Refused("The answer was not saved. Free storage and try again.")
            break
        return Refused(
            "This arrival question is no longer available. Review your arrival manually."
        )

    async def confirm_arrival(
        self,
        key: OccurrenceKey,
        destination: str,
        arrived_at: datetime,
        *,
        expected_revision: int,
        action_id: str,
        original_planned_arrival: datetime | None = None,
    ) -> JourneyRecord | Refused:
        stored = self._writer.st
        record = stored.journey_records.get(okey(key))
        if record is None:
            return Refused("No saved journey reference exists for that service date.")
        try:
            updated = confirm(
                record,
                destination,
                arrived_at,
                now=self._clock.now(),
                expected_revision=expected_revision,
                action_id=action_id,
                original_planned_arrival=original_planned_arrival,
            )
        except ArrivalError as error:
            return Refused(str(error))
        if updated == record:
            return record
        if updated.prompt is not None:
            updated = replace(updated, prompt=replace(updated.prompt, closed=True))
        obligations = stored.obligations
        profile = routing_profile(stored, key.profile_id, record.route_revision)
        if profile is not None and updated.reminder_due(profile.alerts.compensation_reminder):
            now = self._clock.now()
            language = profile.alerts.language
            event = AlertEvent(
                profile.id,
                profile.name,
                key.direction,
                key.service_date,
                None,
                EventKind.COMPENSATION_REMINDER,
                Severity.SILENT,
                None,
                arrival_text(updated, language),
                f"arrival:{okey(key)}:{updated.revision}",
                now,
                AlertFacts(
                    arrival_record=okey(key),
                    arrival_revision=updated.revision,
                    language=language,
                ),
            )
            obligation = replace(
                self._obligation(event, None, now), expires_at=now + timedelta(days=7)
            )
            obligations = (*obligations, obligation)
            updated = updated.queue_reminder()
        candidate = replace(
            stored,
            journey_records={**stored.journey_records, okey(key): updated},
            obligations=obligations,
        )
        if not self._writer.commit_strict(candidate):
            return Refused("Arrival was not saved. Free storage and review this action again.")
        await self._deliver()
        return updated

    async def prepare_recovery(
        self, key: OccurrenceKey, proposal_id: str, origin_place_id: str
    ) -> RecoveryOffer | Refused:
        return await self._recovery.prepare(key, proposal_id, origin_place_id)

    async def select_recovery(
        self,
        key: OccurrenceKey,
        offer_id: str,
        *,
        acknowledge_planned_times: bool = False,
        acknowledge_accessibility_unknown: bool = False,
    ) -> SelectedRecovery | Refused:
        return self._recovery.select(
            key,
            offer_id,
            acknowledge_planned_times=acknowledge_planned_times,
            acknowledge_accessibility_unknown=acknowledge_accessibility_unknown,
        )

    async def confirm_recovery_step(
        self,
        key: OccurrenceKey,
        selection_id: str,
        revision: int,
        step_index: int,
        kind: str,
        place_id: str | None,
        action_id: str,
    ) -> SelectedRecovery | Refused:
        return self._recovery.confirm(
            key, selection_id, revision, step_index, kind, place_id, action_id
        )

    async def stop_recovery(
        self, key: OccurrenceKey, selection_id: str, revision: int
    ) -> SelectedRecovery | Refused:
        state = self._writer.st.occurrences.get(okey(key))
        if state is None or state.selected_recovery is None:
            return Refused("No selected recovery is available.")
        return self._recovery.confirm(
            key, selection_id, revision, state.selected_recovery.index, "stop", None, uuid4().hex
        )

    async def recovery_idle(self) -> None:
        await self._recovery.idle()

    # --- user actions and location ---

    async def act(
        self, profile_id: str, action: UserAction, direction: Direction | None = None
    ) -> Refused | None:
        """`choose`, `leaving` and `not travelling` through the serialised writer (7.13).
        `direction`: only that direction's occurrences are targeted (both share a date).
        Refused when nothing was targeted: an unknown profile or no occurrence to act on. A
        removed profile still running on an occurrence is known (rule 10)."""
        now = self._clock.now()
        self._create_occurrences(now)
        mine = [
            s for s in self._writer.st.occurrences.values()
            if s.key.profile_id == profile_id and direction in (None, s.key.direction)
        ]  # fmt: skip
        target = target_occurrence(mine, action)
        p = None if target is None else self._profile_for(target)
        if target is None or p is None:
            return no_journey(display_name(self._shown_name(profile_id)))
        keys = [target.key]
        if isinstance(action, NotTravelling) and action.whole_day:
            keys = list(whole_day_keys(p, target.key))  # its own route revision's day_offset
            plan = self.state.travel_plans.get(profile_id)
            if plan is not None and not plan.has_return:
                keys = [key for key in keys if key.direction is Direction.OUTBOUND]
        if isinstance(action, NotTravelling):  # written with the skip: an archived occurrence
            self._queue.drop_warnings(keys)  # would no longer read as skipped
        cfg = self._writer.st.config
        revision = target.route_revision if p.travel_plan or cfg is None else cfg.revision
        changes: dict[str, tuple[OccurrenceState, Sequence[AlertEvent]]] = {}
        for key in keys:
            k = okey(key)
            s = self._writer.st.occurrences.get(k) or frozen(
                self._writer.st, fresh_state(key, revision, None)
            )
            ctx = self._ctx(s, now)
            if ctx is not None:
                t = apply_action(s, ctx, action)
                changed = t.state
                events = t.events
                if isinstance(action, Choose) and changed.lock is not s.lock:
                    self._navigation_answers[k] = action.answers
                    nav = self._navigation_event(
                        changed, ctx, train=action.connection.legs[0].train
                    )
                    if nav is not None:
                        events = (*events, nav)
                if isinstance(action, NotTravelling):
                    self._recovery.invalidate(key)
                    recovery = changed.selected_recovery
                    if recovery is not None and recovery.status == "active":
                        changed = replace(
                            changed,
                            selected_recovery=replace(
                                recovery,
                                status="stopped",
                                ended_at=now,
                                revision=recovery.revision + 1,
                            ),
                        )
                changes[k] = (changed, events)
        self._apply(changes, kind=Change.ACTION)
        await self._deliver()
        return None

    async def leaving(
        self, profile_id: str, service_date: date | None = None, direction: Direction | None = None
    ) -> Refused | None:
        """`act` with a `Leaving` tapped now, by the runtime's own clock."""
        return await self.act(profile_id, Leaving(service_date, self._clock.now()), direction)

    async def not_travelling(
        self,
        profile_id: str,
        service_date: date | None = None,
        direction: Direction | None = None,
        *,
        whole_day: bool = False,
    ) -> Refused | None:
        """`act` with a `NotTravelling`."""
        return await self.act(profile_id, NotTravelling(service_date, whole_day), direction)

    async def travelling(
        self,
        profile_id: str,
        service_date: date | None = None,
        direction: Direction | None = None,
        *,
        whole_day: bool = False,
    ) -> Refused | None:
        """Undo an explicit skip after saving it, preserving the journey's physical history."""
        if self._writer.waiting:
            return Refused("An earlier choice is not saved yet. Try again.", RefusalKind.RETRY)
        stored = self._writer.st
        candidate = resume(
            stored, profile_id, service_date, direction, whole_day, self._clock.now()
        )
        if isinstance(candidate, Refused):
            return candidate
        if candidate == stored:
            return None
        if not self._writer.commit_strict(candidate):
            return Refused(
                "Travel choice was not saved. Review storage and try again.", RefusalKind.RETRY
            )
        return None

    def _shown_name(self, profile_id: str) -> str:
        """The name `view` shows for the profile: a removed one keeps its newest occurrence's."""
        p = find_profile(self._writer.st.config, profile_id)
        if p is None:
            mine = [
                s for s in self._writer.st.occurrences.values() if s.key.profile_id == profile_id
            ]
            newest = max(mine, key=lambda s: s.key.service_date, default=None)
            p = None if newest is None else self._profile_for(newest)
        return profile_id if p is None else p.name

    async def choose_at(
        self,
        profile_id: str,
        departure: time,
        train_number: str | None = None,
        service_date: date | None = None,
        direction: Direction | None = None,
        answers: tuple[ProviderAnswer, ...] | None = None,
        station: str | None = None,
        *,
        train: TrainId | None = None,
    ) -> Refused | None:
        """A train named by its clock time (shells): the core finds the occurrence, the station
        and the connection, with one live request under the shared budget (rule 14). A refusal
        of the choice itself is also pushed, loudly. `answers`: a fresh answer from the boarding
        station the caller already holds, so no second request can fail after it. `station`:
        an other boarding station, confirmed only together with the train chosen there."""
        now = self._clock.now()
        self._create_occurrences(now)
        cands = sorted(
            (
                s for s in self._writer.st.occurrences.values()
                if s.key.profile_id == profile_id and not is_resolved(s)
                and service_date in (None, s.key.service_date)
                and direction in (None, s.key.direction)
            ),
            key=lambda s: s.key.service_date,
        )  # fmt: skip
        named = find_profile(self._writer.st.config, profile_id) or next(
            (p for s in cands if (p := self._profile_for(s)) is not None), None
        )
        gone = no_journey(display_name(named.name if named else profile_id))
        target = choice_target(
            cands, departure, train_number, service_date, now, self._writer.st, gone, train=train
        )
        if isinstance(target, Refused):
            return target
        if station is not None:
            target = replace(target, station=station)
        occ = target.occ
        k = okey(occ.key)
        # rule 21: what the choice is judged on must still hold when it is written
        request = OccurrenceRequest.capture(occ)
        if answers is None or target.station != (station or boarding_origin(occ, target.ctx)):
            fetched = await self._fetch_choice(target, k)
            if isinstance(fetched, Refused):
                return fetched
            answers = fetched
        ranked = named_connections(answers[0], target, departure, train_number, train=train)
        if isinstance(ranked, Refused):
            return ranked
        # rule 21: a reload during the request may have removed or archived the occurrence
        now_occ = self._writer.st.occurrences.get(k)
        if now_occ is None or is_resolved(now_occ):
            return gone
        if request.phase_for(now_occ) is ResultPhase.STALE:
            return Refused("your journey changed while NS answered; try again", RefusalKind.RETRY)
        choices = [Choose(occ.key.service_date, c, answers, station) for c in ranked]
        d = occ.key.direction
        why = [self._choice_refusal(profile_id, d, c, gone) for c in choices]
        # the earliest arrival that passes; when none does, the earliest is refused loudly
        i = next((n for n, r in enumerate(why) if r is None), 0)
        return why[i] if await self.act(profile_id, choices[i], d) is None else gone

    # --- other boarding station questions ---

    async def answer_prompt(self, prompt_id: str, answer: str) -> Refused | None:
        """A button on a question about an other boarding station. The short id alone finds
        the occurrence. Yes follows the train asked about and may offer to remember the station;
        Other train offers the next trains there; No and no answer do nothing. Nothing changes
        until NS answered, so a failed request leaves the question open to try again. A question
        made void by a newer decision (a train committed elsewhere, the usual station) expires.
        Remember can still be answered once the trip ended."""
        found = self._open_prompt(prompt_id)
        if found is None or found.prompt is None:
            return Refused("this question has expired")
        q = found.prompt
        if answer not in dict(q.choices):
            return Refused("unknown answer")
        pid, d, day = found.key.profile_id, found.key.direction, found.key.service_date
        if q.stage == "remember":  # also once the trip ended: one strict write either way
            return self._remember_station(found, q.station if answer == "remember" else None)
        if answer == "no":
            return await self.act(pid, SetPrompt(day, None), d)

        def void(s: OccurrenceState | None) -> bool:
            """Answered, or a train from elsewhere committed (a leave, a station fix)."""
            lock = None if s is None else s.lock
            return s is None or (
                lock is not None
                and lock.commitment is Commitment.COMMITTED
                and lock.legs[0].board_station != q.station
            )

        if void(found):
            return Refused("this question has expired")
        request = OccurrenceRequest.capture(found)
        got = await self._trips_from(found, q.station)
        if isinstance(got, Refused):
            return got
        # rule 21: rechecked on what holds now, with no await before the write
        now_occ = self._open_prompt(prompt_id)
        if now_occ is None or void(now_occ):
            return Refused("this question has expired")
        if request.phase_for(now_occ) is ResultPhase.STALE:
            return Refused("your journey changed while NS answered; try again", RefusalKind.RETRY)
        found = now_occ
        if answer == "other" or (q.stage == "pick" and not q.trains):
            # A saved clock-only button needs a fresh offer with train identities.
            refused = self._offer_trains(found, q.station, q.name, got)
            await self._deliver()
            return refused
        train = q.trains.get(answer) if q.stage == "pick" else q.train
        if train is None:
            return Refused("this question has expired")
        refused = await self.choose_at(
            pid,
            train.planned_departure.astimezone(TZ).time(),
            service_date=day,
            direction=d,
            answers=(got,),
            station=q.station,
            train=train,
        )
        if refused is not None:
            return refused  # the question stays open
        if self._open_prompt(prompt_id) is not None:
            refused = await self.act(pid, SetPrompt(day, None), d)
        if refused is None and q.stage == "ask":
            self._offer_remember(okey(found.key), q.station, q.name)
            await self._deliver()
        return refused

    def _open_prompt(self, prompt_id: str) -> OccurrenceState | None:
        """The occurrence asking `prompt_id`. Remember outlives the trip, not its window."""
        now = self._clock.now()

        def open_(s: OccurrenceState) -> bool:
            if not is_resolved(s):
                return True
            ctx = self._ctx(s, now)
            remember = s.prompt is not None and s.prompt.stage == "remember"
            return remember and ctx is not None and to_utc(now) < to_utc(ctx.schedule.window_end)

        return next(
            (
                s for s in self._writer.st.occurrences.values()
                if s.prompt is not None and s.prompt.id == prompt_id and open_(s)
            ),
            None,
        )  # fmt: skip

    def _offer_remember(self, k: str, station: str, name: str) -> None:
        s = self._writer.st.occurrences.get(k)
        ctx = None if s is None else self._ctx(s, self._clock.now())
        if s is None or ctx is None or ctx.profile.location is None:
            return
        if not ctx.profile.location.ask_to_remember_station or station in ctx.remembered:
            return
        if station in ctx.profile.journey(ctx.direction).other_stations:
            return
        t = remember_prompt(s, ctx, name)
        self._apply({k: (t.state, t.events)}, kind=Change.ACTION)

    async def _trips_from(self, found: OccurrenceState, station: str) -> ProviderAnswer | Refused:
        """What leaves from `station` now, asked before anything changes."""
        k = okey(found.key)
        ctx = self._ctx(found, self._clock.now())
        if ctx is None:
            return Refused("this question has expired")
        p, d = ctx.profile, ctx.direction
        q = planning_query(ctx, station, self._clock.now(), required=p.journey(d).transfers)
        deadline = to_utc(self._clock.now()) + POLL_DEADLINE
        got = await self._gate.trips(q, True, ctx.schedule.window_end, deadline)
        self._track_key_rejection(got if isinstance(got, str) else None, k, self._clock.now())
        if isinstance(got, str):
            await self._deliver()
            return Refused(f"NS did not answer ({got}); try again", RefusalKind.RETRY)
        return got

    def _offer_trains(
        self, found: OccurrenceState, station: str, name: str, got: ProviderAnswer
    ) -> Refused | None:
        """Other train: up to three trains from `station` as a new question. The station is
        only confirmed once one is picked, so no pick changes nothing."""
        k = okey(found.key)
        s = self._writer.st.occurrences.get(k)
        ctx = None if s is None else self._ctx(s, self._clock.now())
        if s is None or ctx is None:
            return Refused("this question has expired")
        t = pick_prompt(s, ctx, got, station, name)
        self._apply({k: (t.state, t.events)}, kind=Change.ACTION)
        return None

    def _remember_station(self, s: OccurrenceState, station: str | None) -> Refused | None:
        """Remembered in TCC's own state, never in the profile file; the question closes. None
        (No) only closes it."""
        if self._writer.waiting:
            return Refused("An earlier choice is not saved yet. Try again.", RefusalKind.RETRY)
        st, k = self._writer.st, direction_key(s.key.profile_id, s.key.direction)
        have = st.remembered_stations.get(k, ())
        occ = st.occurrences.get(okey(s.key), s)
        kept = have if station is None or station in have else (*have, station)
        candidate = replace(
            st,
            remembered_stations={**st.remembered_stations, **({k: kept} if kept else {})},
            occurrences={**st.occurrences, okey(s.key): replace(occ, prompt=None)},
        )
        if not self._writer.commit_strict(candidate):
            return Refused("The station was not saved. Try again.", RefusalKind.RETRY)
        return None

    async def forget_station(
        self, profile_id: str, direction: Direction, station: str
    ) -> Refused | None:
        """Take a remembered boarding station off the list."""
        if self._writer.waiting:
            return Refused("An earlier choice is not saved yet. Try again.", RefusalKind.RETRY)
        st, k = self._writer.st, direction_key(profile_id, direction)
        have = st.remembered_stations.get(k, ())
        if station not in have:
            return Refused(f"{station} is not a remembered station of {direction.value} trips")
        rest = tuple(x for x in have if x != station)
        kept = {key: v for key, v in st.remembered_stations.items() if key != k}
        candidate = replace(st, remembered_stations={**kept, **({k: rest} if rest else {})})
        if not self._writer.commit_strict(candidate):
            return Refused("The change was not saved. Try again.", RefusalKind.RETRY)
        return None

    async def _fetch_choice(self, t: ChoiceTarget, k: str) -> tuple[ProviderAnswer, ...] | Refused:
        """The answer naming the train first, then what judges the change to it: from a transfer
        station, a fresh observation of the kept incoming leg, never an older poll's answer
        (rule 1). One deadline for every request: the shell waits 120 s in all."""
        ctx = t.ctx
        end = ctx.schedule.window_end
        deadline = to_utc(self._clock.now()) + POLL_DEADLINE
        asks: list[Sequence[Query]] = [
            (
                Query.for_profile(
                    ctx.profile, t.station, ctx.profile.destination(ctx.direction), t.when
                ),
            )
        ]
        if t.station != boarding_origin(t.occ, ctx):
            asks.insert(0, queries_needed(t.occ, ctx))
        out: tuple[ProviderAnswer, ...] = ()
        for queries in asks:
            got = await self._gate.all_trips(queries, True, end, deadline)
            self._track_key_rejection(got if isinstance(got, str) else None, k, self._clock.now())
            if isinstance(got, str):
                await self._deliver()
                return Refused(f"NS did not answer ({got}); try again", RefusalKind.RETRY)
            out = (*got, *out)
        return out

    def _choice_refusal(
        self, profile_id: str, d: Direction, choice: Choose, gone: Refused
    ) -> Refused | None:
        """The check `act` applies, ridden prefix included, as a dry run (rule 1)."""
        mine = [
            s for s in self._writer.st.occurrences.values()
            if s.key.profile_id == profile_id and s.key.direction is d
        ]  # fmt: skip
        t = target_occurrence(mine, choice)
        ctx = None if t is None else self._ctx(t, self._clock.now())
        if t is None or ctx is None:
            return gone
        events = apply_action(t, ctx, choice).events
        return next((Refused(e.text) for e in events if e.kind is EventKind.CHOOSE_REFUSED), None)

    async def confirm_departure_presence(
        self, pid: str, event: LocationEvent, source: LocationSettings, epoch: int
    ) -> bool:
        """A stationary tracker vouches for the reminder using the saved train board."""
        now = self._clock.now()
        if (
            event.zone is None
            or event.kind != "still"
            or epoch != self._loc_epoch.get(pid, 0)
            or not timedelta() <= to_utc(now) - to_utc(event.at) < DEPARTURE_REMINDER_WINDOW
        ):
            return False
        changes: dict[str, tuple[OccurrenceState, Sequence[AlertEvent]]] = {}
        confirmed = False
        for key, s in self._writer.st.occurrences.items():
            if s.key.profile_id != pid:
                continue
            profile = self._profile_for(s)
            if (
                profile is None
                or profile.location != source
                or event.zone != place_zone(profile, profile.origin(s.key.direction))
            ):
                continue
            candidate = replace(s, zone_reports={**s.zone_reports, event.zone: event.at})
            reminder = self._ledger.departure_reminder(candidate)
            if reminder is None:
                continue
            confirmed = True
            if not is_sent(s.alert_keys, reminder.key):
                changes[key] = candidate, (reminder,)
        if changes:
            self._apply(changes, kind=Change.TICK)
            await self._deliver()
        return confirmed

    async def report_location(
        self,
        profile_id: str,
        event: LocationEvent,
        source: LocationSettings | None = None,
        epoch: int | None = None,
    ) -> bool:
        """Every unresolved occurrence of the profile gets the event with a fresh origin answer;
        False when NS failed one of those requests or its answer went stale (another
        generation), so the event was judged without it.
        With `source` (the settings the event was read under), a profile whose location settings
        differ by the time it would be written drops the event: a switched, disabled or replaced
        source supplies no evidence (8). With `epoch` (`RuntimeView.location_epochs` when the fix
        arrived), any location change since then drops it too, a switch back included."""

        def stale(ctx: Ctx) -> bool:
            if epoch is not None and epoch != self._loc_epoch.get(profile_id, 0):
                return True
            return source is not None and ctx.profile.location != source

        if not (epoch is not None and epoch != self._loc_epoch.get(profile_id, 0)):
            self._note_late_arrival(profile_id, event, source)
        answered = True
        mine = [k for k, s in self._writer.st.occurrences.items() if s.key.profile_id == profile_id]
        for k in mine:
            s = self._writer.st.occurrences.get(k)
            now = self._clock.now()
            ctx = None if s is None else self._ctx(s, now)
            if s is None or ctx is None or is_resolved(s) or stale(ctx):
                continue
            gen, p, d = s.generation, ctx.profile, ctx.direction
            # at the usual station, also after an other one was confirmed: trains from there
            origin = p.origin(d) if event.zone == p.origin(d) else boarding_origin(s, ctx)
            if event.zone in self._provider.positions and other_station_candidate(s, ctx, event):
                origin = present(event.zone)  # what leaves from the station the phone is at
            got = await self._gate.trips(
                planning_query(ctx, origin, now, required=p.journey(d).transfers), True, None
            )
            qs = location_queries(s, ctx, event)  # the locked trains, from where they leave
            more = await self._gate.all_trips(qs, True, None) if qs else ()
            failed = got if isinstance(got, str) else None
            answer = None if isinstance(got, str) else got
            failed_more = more if isinstance(more, str) else None
            watched = () if isinstance(more, str) else more
            now = self._clock.now()
            # a rejected key on either request is reported; a healthy first answer clears an outage
            self._track_key_rejection("auth" if failed_more == "auth" else failed, k, now)
            # re-read after the request: an occurrence skipped, archived or edited meanwhile is
            # never written back from the old copy (rule 21)
            s = self._writer.st.occurrences.get(k)
            ctx = None if s is None else self._ctx(s, now)
            if s is None or ctx is None or is_resolved(s) or stale(ctx):
                continue
            answered = answered and failed is None and failed_more is None and s.generation == gen
            if s.generation != gen:
                # an answer asked under another generation is stale; the report itself still counts
                answer, watched = None, ()
            t = on_location(s, ctx, event, answer, watched)
            if (
                answer is not None
                and failed_more is None
                and p.alerts.checked_alternatives
                and any(alert_facts(e).alternative is not None for e in t.events)
            ):
                self._memory.option_boards[k] = (answer, *watched)
            self._apply({k: (t.state, t.events)})
        await self._deliver()
        return answered

    def _note_late_arrival(
        self, profile_id: str, event: LocationEvent, source: LocationSettings | None
    ) -> None:
        """The phone's first presence at a trip's destination once following ended (the
        occurrence resolved or archived): the minimum stay counts from it (`stay_from`). Only
        within FOLLOW_LIMIT of the train's arrival, for the newest such trip, never overwritten."""
        st, p = self._writer.st, find_profile(self._writer.st.config, profile_id)
        if event.kind == "leave" or event.zone is None or p is None:
            return
        if source is not None and p.location != source:
            return
        at = to_utc(event.at)
        found = [
            (k, r)
            for k, r in st.journey_records.items()
            if r.key.profile_id == profile_id
            and r.seen_at is None
            and r.train_arrival is not None
            and event.zone in (r.destination, place_zone(p, r.destination))
            and to_utc(r.train_arrival) <= at < to_utc(r.train_arrival) + FOLLOW_LIMIT
            and ((s := st.occurrences.get(k)) is None or is_resolved(s))
        ]
        if not found:
            return
        k, r = max(found, key=lambda kr: to_utc(present(kr[1].train_arrival)))
        records = {**st.journey_records, k: replace(r, seen_at=event.at)}
        self._writer.commit(replace(st, journey_records=records), Change.ACTION)

    # --- reload (5.2, rule 10) ---

    def _refuse(self, errors: Sequence[ProfileProblem] | str, now: datetime) -> None:
        reason = errors if isinstance(errors, str) else _reasons(errors)
        self._reload.reject(reason)
        if not self._writer.store_ok and reason == self._reload.announced:
            return  # the same file retried while its write fails (rule 22): told once
        self._reload.announced = reason
        self._app_warning(EventKind.PROFILE_REFUSED, f"profile change refused: {reason}.", now)

    async def sync_profile(
        self,
        profile_id: str,
        extra_dates: tuple[date, ...],
        outbound_buffer_min: int,
        return_buffer_min: int,
    ) -> Refused | None:
        """Accept dated household inputs without replacing the saved route or travel plans."""

        def valid(text: str) -> bool:
            profiles, errors = parse_profiles(
                text, self.known_stations, available_channels=self.available_channels
            )
            if errors:
                return False
            state = self.state
            revision = state.config.revision if state.config is not None else 0
            candidate = replace(state, config=Config(revision, tuple(profiles)))
            if reason := new_regular_conflict(state, candidate, self.now()):
                raise ValueError(reason)
            return True

        try:
            updated = update_schedule(
                self._path,
                profile_id,
                extra_dates,
                outbound_buffer_min,
                return_buffer_min,
                validate=valid,
            )
        except (OSError, UnicodeError):
            return Refused("The schedule could not be written. Check storage and try again.")
        except ValueError as error:
            return Refused(str(error))
        return await self.reload(just_saved=updated)

    async def reload(self, *, just_saved: str | None = None) -> Refused | None:
        request = self._reload.begin()
        now = self._clock.now()
        self._drop_excluded_profiles(now)
        applied: Config | None = None
        try:
            if just_saved is None:
                text = await asyncio.to_thread(self._path.read_text, encoding="utf-8")
            else:
                # A timetable button must commit the adoption before a probe can retire it.
                text = self._path.read_text(encoding="utf-8")
                if text != just_saved:
                    return Refused("The profile file changed. Review it and try again.")
        except (OSError, UnicodeDecodeError) as e:
            if not self._reload.current(request):
                return Refused(
                    "Another profile reload replaced this request. Try again.", RefusalKind.RETRY
                )
            if isinstance(e, FileNotFoundError) and self.config is None:
                if self._profile_setup:
                    await self._fetch_stations()
                    if not self._reload.current(request):
                        return Refused(
                            "Another profile reload replaced this request. Try again.",
                            RefusalKind.RETRY,
                        )
                self._reload.refusal = None
                self._reload.phase = (
                    ReloadPhase.READY if self._profile_setup else ReloadPhase.UNCONFIGURED
                )
                self._reload.pending = PendingEditPhase.NONE
            else:
                self._refuse(f"cannot read {self._path.name} ({e})", now)
        else:
            if not self._reload.current(request):
                return Refused(
                    "Another profile reload replaced this request. Try again.", RefusalKind.RETRY
                )
            self._reload.refusal = None
            old, today = self._writer.st.config, now.astimezone(TZ).date()
            if self._require_stations and self.known_stations is None:
                await self._fetch_stations()
                if not self._reload.current(request):
                    return Refused(
                        "Another profile reload replaced this request. Try again.",
                        RefusalKind.RETRY,
                    )
                old = self._writer.st.config
            cfg, errors = load_config(
                text, self.known_stations, old, today, available_channels=self.available_channels
            )
            unchecked = self._require_stations and self.known_stations is None
            if unchecked and cfg is not None and cfg is not old and cfg.profiles:
                # 5.3: an edit (or a first configuration, even one with a refused profile) whose
                # codes cannot be checked waits; the last valid configuration keeps running (5.2)
                reason = (
                    "the NS station list is unavailable, so station codes cannot be checked;"
                    " the last valid configuration keeps running and the change is tried again"
                )
                if errors:
                    reason = f"{_reasons(errors)}; {reason}"
                if request.pending is not PendingEditPhase.STATIONS:
                    self._refuse(reason, now)
                self._reload.reject(reason, waiting_stations=True)
            else:
                self._reload.phase = ReloadPhase.READY
                self._reload.pending = PendingEditPhase.NONE
                if errors:
                    self._refuse(errors, now)
                if cfg is not None and cfg is not old:
                    excluded = self._excluded_profiles()
                    if excluded:
                        cfg = replace(
                            cfg, profiles=tuple(p for p in cfg.profiles if p.id not in excluded)
                        )
                    self._apply_config(cfg, now)
                    applied = cfg
        self._apply({})
        skipped = set()
        for p in self.config.profiles if self.config else ():
            if p.home_station == p.work_station:
                key = (p.id, p.home_station)
                skipped.add(key)
                if key not in self._same_station_warnings:
                    log.warning(
                        "Skipping profile %s: home and work are both %s; pick two different stations.",
                        p.name,
                        p.home_station,
                    )
        self._same_station_warnings = skipped
        if applied is not None and self._writer.waiting:
            self._mtime = None  # not written, so not active: the file watch tries again (r22)
        await self._deliver()

        if not self._reload.current(request):
            return Refused(
                "Another profile reload replaced this request. Try again.", RefusalKind.RETRY
            )
        if self._reload.refusal is not None:
            return Refused(self._reload.refusal)
        if not self._writer.store_ok or self._writer.waiting:
            return Refused(
                "The profiles were not saved. Review storage and try again.", RefusalKind.RETRY
            )
        return None

    def _stations_due(self) -> bool:
        last = self._stations_tried
        gap = timedelta(seconds=POLL_EVERY_S)
        return last is None or to_utc(self._clock.now()) - to_utc(last) >= gap

    async def _fetch_stations(self) -> None:
        """At most once per poll interval: the station list through the shared budget."""
        if not self._stations_due():
            return
        self._stations_tried = self._clock.now()
        got = await self.stations()
        if got:  # an empty list checks nothing
            self._remember_stations(got)

    def _remember_stations(self, stations: frozenset[str]) -> None:
        self.known_stations = stations
        if self._on_stations is not None:
            self._on_stations(stations)

    def _drop_excluded_profiles(self, now: datetime) -> None:
        excluded = self._excluded_profiles()
        st = self._writer.st
        if not excluded or st.config is None:
            return
        active = tuple(p for p in st.config.profiles if p.id not in excluded)
        occurrences = {}
        for key, occurrence in st.occurrences.items():
            if occurrence.key.profile_id in excluded:
                self._memory.forget(key)
                self._navigation_answers.pop(key, None)
            else:
                occurrences[key] = occurrence
        for copy_id, copy in tuple(self._queue.copies.items()):
            if copy.obligation.event.profile_id in excluded:
                self._queue.drop(copy_id)
        self._writer.propose(
            replace(
                st,
                occurrences=occurrences,
                obligations=tuple(o for o in st.obligations if o.event.profile_id not in excluded),
            )
        )
        if active != st.config.profiles:
            self._apply_config(Config(st.config.revision + 1, active), now)

    def _apply_config(self, new: Config, now: datetime) -> None:
        self._recovery.invalidate()
        state = self._writer.st
        old, today = state.config, now.astimezone(TZ).date()
        was = {p.id: p.location for p in (old.profiles if old else ())}
        now_loc = {p.id: p.location for p in new.profiles}
        next_state = replace(state, config=new)
        for plan in state.travel_plans.values():
            was[plan.id] = inherited_preferences(state, plan.profile).location
            now_loc[plan.id] = inherited_preferences(next_state, plan.profile).location
        for pid in was.keys() | now_loc.keys():
            if was.get(pid) != now_loc.get(pid):
                self._loc_epoch[pid] = self._loc_epoch.get(pid, 0) + 1
        snaps = {**self._writer.st.config_snapshots, new.revision: new}
        occs = {}
        for k, s in state.occurrences.items():
            # its schedule, read before the history is re-seeded below
            s = frozen(self._writer.st, s)
            route = find_profile(snaps.get(s.route_revision) or old, s.key.profile_id)
            if route is not None and route.travel_plan:
                prior = inherited_preferences(state, route)
                changed = inherited_preferences(next_state, route)
                if prior.location != changed.location:
                    s = self._clear_origin_presence(s, prior, changed)
                    s = replace(s, generation=s.generation + 1)
                occs[k] = s
                continue
            p = find_profile(new, s.key.profile_id)
            previous_profile = self._profile_for(s)
            previous_configured = find_profile(old, s.key.profile_id)
            if (
                p is not None
                and previous_configured is not None
                and p.alerts.language != previous_configured.alerts.language
                and replace(
                    p, alerts=replace(p.alerts, language=previous_configured.alerts.language)
                )
                == previous_configured
            ):
                # Wording changes leave fresh train evidence and in-flight checks valid.
                occs[k] = s
                continue
            decision = route_decision(
                s, route is not None and p is not None and same_route(route, p)
            )
            if route is not None and route.home_station == route.work_station:
                decision = RouteDecision.RECREATE  # an invalid old route must not retain its lock
            if decision is RouteDecision.ADOPT:
                rev = new.revision
            elif decision is RouteDecision.RETAIN:
                rev = s.route_revision  # locked or riding: runs on its route revision (rule 10)
            else:  # not locked yet: created again from the new route when its window opens
                self._memory.forget(k)  # what was seen of the old route is no evidence for it
                self._navigation_answers.pop(k, None)
                continue
            moved = replace(s, route_revision=rev, settings_revision=new.revision)
            if route is not None and p is not None and was.get(p.id) != p.location:
                moved = self._clear_origin_presence(moved, previous_profile or route, p)
            if effective_profile(snaps, new, moved) != previous_profile:
                moved = replace(moved, generation=s.generation + 1)  # in-flight results are stale
            occs[k] = moved
        baselines, ledgers = _rebased(self._writer.st, old, new, today)
        st = self._writer.st
        records = dict(st.journey_records)
        for k, record in records.items():
            if record.prompt is None or record.prompt.closed:
                continue
            profile = routing_profile(
                replace(st, config=new), record.key.profile_id, record.route_revision
            )
            if (
                profile is None
                or not arrival_prompt_enabled(profile.alerts)
                or (k in st.occurrences and k not in occs)
            ):
                records[k] = replace(record, prompt=replace(record.prompt, closed=True))
        self._writer.propose(replace(
            st, config=new, config_snapshots=snaps, occurrences=occs,
            baselines=baselines, lookahead=ledgers, journey_records=records,
            brief_days={pid: day for pid, day in self._writer.st.brief_days.items() if pid in now_loc},
        ))  # fmt: skip

    @staticmethod
    def _clear_origin_presence(s: OccurrenceState, old: Profile, new: Profile) -> OccurrenceState:
        direction = s.key.direction
        origin_zones = {place_zone(p, p.origin(direction)) for p in (old, new)}
        return replace(
            s,
            zone_reports={k: v for k, v in s.zone_reports.items() if k not in origin_zones},
            wifi_reports={k: v for k, v in s.wifi_reports.items() if k not in origin_zones},
        )

    async def reload_if_changed(self) -> None:
        """The file watch: reload when the file's mtime changes (or it disappears)."""
        try:
            mtime: int | None = (await asyncio.to_thread(self._path.stat)).st_mtime_ns
        except OSError:
            mtime = None
        if mtime != self._mtime or (
            self._reload.pending is PendingEditPhase.STATIONS and self._stations_due()
        ):
            self._mtime = mtime
            await self.reload()
        elif self._require_stations and self.known_stations is None and self._stations_due():
            # nothing waits, but station zones need the list (8): a failed fetch is retried (7.11)
            await self._fetch_stations()
            self._apply({})
            await self._deliver()

    # --- look-ahead (7.10, rule 21) ---

    async def lookahead_once(self, *, since: datetime | None = None) -> None:
        excluded = self._excluded_profiles()
        due = [(pid, d) for pid, d in directions_due(self._writer.st, since) if pid not in excluded]
        if not due:
            return
        works = await self._fetch_works()
        if works is None:  # refused by the shared cooldown: retried by `daily`
            return
        for pid, d in due:
            # the profile as configured now: one held across an earlier direction's requests
            # could be stamped with a newer revision than its own (rule 21)
            p = find_profile(self._writer.st.config, pid)
            if p is not None and p.home_station != p.work_station:
                await self._lookahead_direction(p, d, works)
        await self._deliver()

    async def _listing[T: (PlannedWorks, frozenset[str])](
        self, ask: Callable[[], Awaitable[T]], who: str
    ) -> T | PollFailure | None:
        """A list from the provider under the shared budget, a rejected key reported as `who`;
        None when the budget refuses (an accepted key ends the outage, 7.11)."""
        now = self._clock.now()
        got = await self._gate.listing(ask, who)
        if got is not None:
            self._track_key_rejection(got if isinstance(got, str) else None, who, now)
        return got

    async def _fetch_works(self) -> PlannedWorks | None:
        """None only when the shared budget refuses; a failed lookup is coverage `unknown`, so
        the probes still run and none is clean (7.10)."""
        got = await self._listing(self._provider.planned_works, "lookahead")
        return PlannedWorks((), "unknown") if isinstance(got, str) else got

    async def stations(self) -> frozenset[str] | None:
        """The NS station list through the shared budget (rule 14); None when the shared budget
        refuses or the request fails."""
        got = await self._listing(self._provider.stations, "stations")
        return None if isinstance(got, str) else got

    async def preview_setup(self, outbound: Query, return_: Query) -> tuple[ProviderAnswer, ...]:
        """Use the same request budget as the running companion for a setup preview."""
        now = self._clock.now()
        got = await self._gate.all_trips((outbound, return_), False, None)
        self._track_key_rejection(got if isinstance(got, str) else None, "setup", now)
        return () if isinstance(got, str) else got

    def _quick_trip_refusal(self, language: MessageLanguage) -> Refused | None:
        config = self.config
        if config is not None and any(not p.alerts.quick_trip for p in config.profiles):
            return Refused(message("trip.disabled", language))
        if not self.started or self._reload.pending is PendingEditPhase.STATIONS:
            return Refused(message("trip.settings_pending", language), RefusalKind.RETRY)
        return None

    def _note_on_demand_key(self, got: object) -> None:
        """A question reports a rejected key only while nothing is followed: otherwise the live
        polls judge the key, and a question neither raises nor clears their warning."""
        if self.config is None and not self.state.travel_plans:
            self._track_key_rejection(
                "auth" if got == "auth" else None, "trip question", self.now()
            )

    async def _trip_stations(
        self, origin: str, destination: str, language: MessageLanguage
    ) -> tuple[str, str, Stations] | Refused:
        """The shared gate of both trip checks: switch, 30-second limit and station names."""
        if refusal := self._quick_trip_refusal(language):
            return refusal
        tick = monotonic()
        if tick < self._next_quick_trip:
            return Refused(message("trip.cooldown", language), RefusalKind.RETRY)
        self._next_quick_trip = tick + 30
        known = self.known_stations
        if not known:
            got = await self._on_demand.listing(self._provider.stations, "station list")
            self._note_on_demand_key(got)
            if got == "auth":
                return Refused(message("trip.auth", language), RefusalKind.RETRY)
            if not got or isinstance(got, str):
                return Refused(message("trip.catalogue", language), RefusalKind.RETRY)
            if not self.known_stations:
                self._remember_stations(got)
            known = self.known_stations or got
        catalogue = known if isinstance(known, Stations) else Stations(dict.fromkeys(known, ()))
        start = resolve_station(catalogue, origin, language)
        if isinstance(start, Refused):
            return start
        end = resolve_station(catalogue, destination, language)
        if isinstance(end, Refused):
            return end
        if start == end:
            return Refused(message("trip.station_same", language))
        if refusal := self._quick_trip_refusal(language):
            return refusal
        return start, end, catalogue

    def _shared_language(self) -> MessageLanguage:
        return common_language(
            p.alerts.language for p in (self.config.profiles if self.config else ())
        )

    async def check_earlier_trains(
        self, origin: str, destination: str, until: time | None = None
    ) -> dict[str, Any] | Refused:
        """What today's trains up to `until` did. Changes and notifies nothing."""
        language = self._shared_language()
        window = Window.ending(self.now(), until)
        answers: list[ProviderAnswer] = []
        records: dict[TrainId, TrainRecord] = {}
        shown: list[Leg] = []
        truncated = False
        try:
            async with asyncio.timeout(DEADLINE_S):
                stations = await self._trip_stations(origin, destination, language)
                if isinstance(stations, Refused):
                    return stations
                start, end, catalogue = stations
                at: datetime | None = window.start
                while at is not None and len(answers) < MAX_SEARCHES:
                    query = Query(start, end, at)
                    answer = await self._on_demand.trips(query, live=False, window_end=None)
                    self._note_on_demand_key(answer)
                    if answer == "auth":
                        return Refused(message("trip.auth", language), RefusalKind.RETRY)
                    if isinstance(answer, str):
                        return Refused(message("trip.unavailable", language), RefusalKind.RETRY)
                    answers.append(answer)
                    at, sure = next_search(answer, window)
                    truncated = truncated or not sure
                legs = [x for x in first_legs(answers) if window.holds(x.train.planned_departure)]
                shown = legs[-MAX_TRAINS:]
                truncated = truncated or at is not None or len(shown) < len(legs)
                for leg in shown:
                    ask = functools.partial(self._provider.train_record, leg.train)
                    record = await self._on_demand.listing(ask, "earlier trains")
                    if isinstance(record, TrainRecord):
                        records[leg.train] = record
        except TimeoutError:
            if not shown:
                return Refused(message("trip.unavailable", language), RefusalKind.RETRY)
            # a train without a record is shown as unknown, never as one that ran
        if refusal := self._quick_trip_refusal(language):
            return refusal
        now = self.now()
        if now.astimezone(TZ).date() != window.until.date():  # past midnight the records are gone
            return Refused(message("trip.unavailable", language), RefusalKind.RETRY)
        return earlier_result(
            shown,
            records,
            start,
            end,
            window,
            now,
            catalogue,
            truncated=truncated,
            language=language,
        )

    async def check_trip(self, origin: str, destination: str) -> dict[str, Any] | Refused:
        """Check upcoming options without changing or notifying about a followed journey."""
        language = self._shared_language()
        stations = await self._trip_stations(origin, destination, language)
        if isinstance(stations, Refused):
            return stations
        start, end, catalogue = stations
        query = Query(start, end, self.now().astimezone(TZ))
        answer = await self._on_demand.trips(query, live=False, window_end=None)
        self._note_on_demand_key(answer)
        if answer == "auth":
            return Refused(message("trip.auth", language), RefusalKind.RETRY)
        if refusal := self._quick_trip_refusal(language):
            return refusal
        if isinstance(answer, str) or answer.query != query:
            return Refused(message("trip.unavailable", language), RefusalKind.RETRY)
        return trip_result(answer, catalogue, self.now(), language)

    async def _lookahead_direction(
        self,
        p: Profile,
        d: Direction,
        works: PlannedWorks,
        *,
        evening_day: date | None = None,
        answers: dict[Query, ProviderAnswer] | None = None,
    ) -> None:
        run = await self._probe_lookahead(
            p, d, works, day=evening_day, evening=evening_day is not None, answers=answers
        )
        if evening_day is not None and (
            self._clock.now().astimezone(TZ).date() + timedelta(days=1) != evening_day
        ):
            return
        if run is not None:
            self._apply_lookahead_run(p, d, run)

    def _apply_lookahead_run(self, p: Profile, d: Direction, run: ProbedRun) -> None:
        st = self._writer.st
        key = direction_key(p.id, d)
        applied = apply_run(
            st,
            self._queue,
            p,
            d,
            run,
            track_adoptions=True,
            pending_ledger=self._writer.judged_state().lookahead.get(key),
        )
        if applied is None:
            return
        if run.evening_day is None:
            self._writer.commit(applied, Change.LOOKAHEAD)
            return
        ledger = applied.lookahead[key]
        existing = {o.id for o in st.obligations}
        pinned = {
            o.id: self._pin_targets(o, self._ledger) for o in ledger.pending if o.id not in existing
        }
        self._writer.commit_strict(
            replace(
                applied,
                lookahead={
                    **applied.lookahead,
                    key: replace(
                        ledger, pending=tuple(pinned.get(o.id, o) for o in ledger.pending)
                    ),
                },
                obligations=tuple(pinned.get(o.id, o) for o in applied.obligations),
            )
        )

    async def _probe_lookahead(
        self,
        p: Profile,
        d: Direction,
        works: PlannedWorks,
        *,
        day: date | None = None,
        evening: bool = False,
        snapshot: Sequence[ProviderAnswer] = (),
        answers: dict[Query, ProviderAnswer] | None = None,
    ) -> ProbedRun | None:
        start = self._clock.now()
        starting_state = self._writer.st
        config = starting_state.config
        if config is None or p.id in self._excluded_profiles():
            return None

        async def before_trip() -> None:
            if day is not None or p.alerts.custom_timetable_horizon:
                await self._pace_lookahead_trip()
            current = self._writer.st
            if (
                current.config is None
                or p.id in self._excluded_profiles()
                or current.config.revision != config.revision
                or current.travel_revision != starting_state.travel_revision
            ):
                raise _ObsoleteLookahead

        partial = False

        async def probe(queries: Sequence[Query]) -> tuple[ProviderAnswer, ...] | PollFailure:
            nonlocal partial
            # Two local clock readings can name different instants when daylight saving ends.
            keyed = {replace(q, at=to_utc(q.at)): q for q in queries}
            reused = {} if answers is None else {k: answers[k] for k in keyed if k in answers}

            def received(answer: ProviderAnswer) -> None:
                key = replace(answer.query, at=to_utc(answer.query.at))
                reused[key] = answer
                if answers is not None:
                    answers[key] = answer

            missing = [q for k, q in keyed.items() if k not in reused]
            if missing:
                got = await self._gate.all_trips(
                    missing, False, None, before_trip=before_trip, received=received
                )
                self._track_key_rejection(got if isinstance(got, str) else None, "lookahead", start)
                if isinstance(got, str):
                    if not (evening and reused):
                        return got
                    partial = True
            return tuple(reused[k] for k in keyed if k in reused)

        try:
            run = await probe_direction(
                starting_state,
                p,
                d,
                works,
                start,
                probe,
                day=day,
                evening=evening,
                snapshot=snapshot,
            )
            if p.id in self._excluded_profiles():
                return None
            return replace(run, probe_finished=False) if partial and run is not None else run
        except _ObsoleteLookahead:
            return None

    async def _brief_row(
        self,
        p: Profile,
        d: Direction,
        day: date,
        works: PlannedWorks,
        disruptions: ActiveDisruptions | None,
    ) -> BriefRow:
        sd = service_date(p, d, day)
        key = OccurrenceKey(p.id, d, sd)
        now = self._clock.now()
        st = self._writer.st
        planned = daily_brief.schedule(st, p, d, day).first_departure
        occurrence = st.occurrences.get(okey(key))
        context = self._ctx(occurrence, now) if occurrence is not None else None
        boards = self._memory.boards.get(okey(key), ())
        observed = None
        if occurrence is not None and context is not None and same_route(context.profile, p):
            observed = self._with_weather(occurrence_view(occurrence, context, boards), (p,), now)
        snapshot = tuple(
            a
            for a in boards
            if observed is not None
            and timedelta(0) <= to_utc(now) - to_utc(a.fetched_at) < FRESH_FOR
            and (a.query.origin, a.query.destination) == (p.origin(d), p.destination(d))
        )
        run = None
        if (
            snapshot
            or to_utc(planned) > to_utc(now)
            and not (observed and observed.health.fresh and observed.legs)
        ):
            run = await self._probe_lookahead(p, d, works, day=day, snapshot=snapshot)
        now = self._clock.now()
        station = p.origin(d)
        target = planned
        if observed is not None and observed.legs and observed.health.fresh:
            leg = observed.legs[0]
            station, target = leg.board, leg.departure or leg.planned_departure
        elif run is not None:
            whole = next((r.connection for r in run.results if r.leg_index is None), None)
            if whole is not None:
                station, target = whole.legs[0].board.code, expected_departure(whole)
        weather = (
            self._weather.snapshot(station, self._provider.positions[station], target, now)
            if self._weather is not None
            and p.alerts.weather
            and station in self._provider.positions
            and to_utc(target) >= to_utc(now)
            else None
        )
        return daily_brief.build_row(
            p,
            d,
            day,
            planned,
            observed,
            () if run is None else run.results,
            daily_brief.has_works_warning(st, p, d, sd),
            works,
            weather,
            disruptions,
            now,
            self.known_stations if isinstance(self.known_stations, Stations) else None,
        )

    async def _morning_brief(
        self,
        p: Profile,
        revision: int,
        day: date,
        works: PlannedWorks,
        disruptions: ActiveDisruptions | None,
    ) -> None:
        st = self._writer.st
        travel_revision = st.travel_revision
        directions = daily_brief.open_directions(st, p, day, self._clock.now())
        rows = []
        for d in directions:
            st = self._writer.st
            if (
                st.config is None
                or st.config.revision != revision
                or st.travel_revision != travel_revision
            ):
                return
            if d in daily_brief.open_directions(st, p, day, self._clock.now()):
                rows.append(await self._brief_row(p, d, day, works, disruptions))
        st = self._writer.st
        now = self._clock.now()
        if (
            st.config is None
            or st.config.revision != revision
            or st.travel_revision != travel_revision
            or now.astimezone(TZ).date() != day
            or st.brief_days.get(p.id) == day
        ):
            return
        eligible = daily_brief.open_directions(st, p, day, now)
        message = daily_brief.obligation(
            p, revision, day, now, [r for r in rows if r.direction in eligible]
        )
        self._writer.commit_strict(
            replace(
                st,
                brief_days={**st.brief_days, p.id: day},
                obligations=(
                    st.obligations
                    if message is None
                    else (*st.obligations, self._pin_targets(message, self._ledger))
                ),
            )
        )

    async def scheduled_lookahead_once(self) -> None:
        """One batch shares its works listing and request budget across all due checks."""
        st = self._writer.st
        config = st.config
        now = self._clock.now()
        day = now.astimezone(TZ).date()
        excluded = self._excluded_profiles()
        batch = [
            due
            for due in daily_brief.due(st, now, self._lookahead_at)
            if due.profile.id not in excluded
        ]
        if config is None or not batch:
            return
        works = await self._fetch_works()
        if works is not None:
            await self._scheduled_timetable(batch, config, day, works)
        if self.config == config and self._clock.now().astimezone(TZ).date() == day:
            mornings = [due for due in batch if due.morning and not self._writer.waiting]
            if mornings:
                await self._morning_briefs(
                    mornings, config, day, works or PlannedWorks((), "unknown")
                )
        await self._deliver()

    async def _scheduled_timetable(
        self, batch: Sequence[daily_brief.Due], config: Config, day: date, works: PlannedWorks
    ) -> None:
        answers: dict[Query, ProviderAnswer] = {}
        for due in batch:
            for d in due.horizon:
                if self.config != config or self._clock.now().astimezone(TZ).date() != day:
                    return
                await self._lookahead_direction(due.profile, d, works, answers=answers)
            for d in due.evening:
                if self.config != config or self._clock.now().astimezone(TZ).date() != day:
                    return
                if not self._writer.waiting and self._gate.budget.allow(
                    self._clock.now(), live=False
                ):
                    await self._lookahead_direction(
                        due.profile, d, works, evening_day=day + timedelta(days=1), answers=answers
                    )

    async def _morning_briefs(
        self, batch: Sequence[daily_brief.Due], config: Config, day: date, works: PlannedWorks
    ) -> None:
        disruptions = None
        if any(enabled(due.profile.alerts, EventKind.DISRUPTION) for due in batch):
            cached = self._active_feed
            disruptions = (
                cached[1]
                if cached is not None
                and timedelta(0) <= to_utc(self._clock.now()) - to_utc(cached[0]) < FRESH_FOR
                else await self._fetch_active_disruptions()
            )
        stations = tuple(
            due.profile.origin(d)
            for due in batch
            if due.profile.alerts.weather
            for d in due.morning
        )
        if self.config == config and stations:
            try:
                async with asyncio.timeout(8):
                    await self._refresh_weather(stations)
            except TimeoutError:
                pass  # The brief uses any forecast the provider has already cached.
        for due in batch:
            if self.config != config or self._clock.now().astimezone(TZ).date() != day:
                return
            if not self._writer.waiting:
                await self._morning_brief(due.profile, config.revision, day, works, disruptions)

    async def _pace_lookahead_trip(self) -> None:
        # Background trips share one cadence across profiles. Live polls never wait on this lock.
        async with self._lookahead_slot:
            now = to_utc(self._clock.now())
            if self._next_lookahead_trip is not None and self._next_lookahead_trip > now:
                await self._clock.sleep((self._next_lookahead_trip - now).total_seconds())
            self._next_lookahead_trip = to_utc(self._clock.now()) + LOOKAHEAD_TRIP_INTERVAL

    # --- start, reconcile and the loops ---

    async def start(self) -> None:
        now = self._clock.now()
        self._lifecycle.begin(now, asyncio.current_task())
        try:
            await self._refresh_destinations()
            await self._load_and_reconcile(now)
            self._lifecycle.reconciled()
            self._apply({})
            await self._deliver()
            self._lifecycle.running()
        except BaseException:
            self._lifecycle.phase = RuntimePhase.FAILED
            self._lifecycle.reconcile_started_at = None
            raise
        self._refresh_vehicles_soon()
        self._refresh_weather_soon()
        self._refresh_digest_soon()
        self._recovery.refresh_soon()

    async def _load_and_reconcile(self, now: datetime) -> None:
        lost = None
        try:
            loaded = self._store.load()
        except StorageError as e:
            loaded, lost = None, str(e)
        st = self._writer.st
        if loaded is not None:
            primary = self._legacy_adoption_destination()
            st = restore_adoptions(
                _restarted(loaded),
                now.astimezone(TZ).date(),
                primary if primary == self._primary_destination() else None,
            )
            self._queue.restore(loaded, preserve=lambda o: not self._routing_ready_in(loaded, o))
        self._writer.begin(replace(st, started_before=True))
        if lost is not None:  # rule 22: fresh state, loud, and a write clears "state lost"
            self._app_warning(EventKind.STORAGE_FAILED, f"saved state was lost ({lost}).", now)
        try:
            self._mtime = self._path.stat().st_mtime_ns
        except OSError:
            self._mtime = None
        await self.reload()
        self._create_occurrences(now)
        # deterministic reconcile: one fresh poll per unarchived occurrence (rule 11)
        await self._poll_occurrences()

    async def run_forever(self, *, started: bool = False) -> None:
        """Starts (unless `started`) with the watchdog already running, so a slow reconcile is
        watched too (rule 12); every loop keeps fixed start times, a slow step eats into its own
        interval instead of adding to it (7.1)."""
        owner = present(asyncio.current_task())
        self._lifecycle.claim_runner(started, owner)
        c = self._clock

        async def daily() -> None:
            while True:
                try:
                    await self.scheduled_lookahead_once()
                except Exception:
                    log.exception("look-ahead failed")
                now = self._clock.now().astimezone(TZ)
                config = self.config
                waits: list[float] = [POLL_EVERY_S]
                for p in config.profiles if config is not None else ():
                    for slot in daily_brief.slots(p, now.date(), self._lookahead_at):
                        if to_utc(slot) > to_utc(now):
                            waits.append((to_utc(slot) - to_utc(now)).total_seconds())
                await c.sleep(min(waits))

        async def main() -> None:
            if not started:
                self._lifecycle.initialize(owner, present(asyncio.current_task()))
                await self.start()
            await _run_together(
                every(c, POLL_EVERY_S, self.poll_once),
                every(c, FILE_EVERY_S, self.reload_if_changed),
                daily(),
            )

        # main first: start() loads the store before its first await, so the watchdog never
        # judges the empty state
        try:
            await _run_together(main(), every(c, WATCHDOG_EVERY_S, self.watchdog_once))
        finally:
            self._lifecycle.phase = RuntimePhase.STOPPING
            try:
                try:
                    await self._queue.stop()
                finally:
                    await self.stop_vehicle_context()
                    await self.stop_weather()
                    await self.stop_works_digest()
                    await self._wake_refresh.stop()
                    await self._partner_refresh.stop()
                    await self._recovery.stop()
                    self._lifecycle.phase = RuntimePhase.STOPPED
            finally:
                self._lifecycle.release_runner(owner)
