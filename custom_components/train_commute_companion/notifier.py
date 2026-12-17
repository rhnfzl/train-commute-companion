"""The HA delivery port: a bus event for automations, then a companion-app push."""

import asyncio
import hashlib
import inspect
import json
import logging
import threading
import time
from collections.abc import Callable
from enum import StrEnum
from types import ModuleType
from typing import Any, cast

from aiohttp import ClientSession
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, EventOrigin, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from train_commute_companion.calendar import to_utc
from train_commute_companion.model import AlertEvent, Direction, EventKind, Severity, alert_facts
from train_commute_companion.navigation import MAP_LABELS
from train_commute_companion.notify import NotificationPaused, event_fields

from .const import (
    DEFAULT_LOUD_STYLE,
    DOMAIN,
    EVENT_ALERT,
    LOCAL_PUSH_SETTLE_S,
    LOUD_STYLES,
    NOTIFY_BACKOFF_S,
    NOTIFY_TIMEOUT_S,
    LoudStyle,
)

_LOGGER = logging.getLogger(__name__)

MOBILE_APP = "mobile_app"
_MEMORY_CAP = 1000


class PushPhase(StrEnum):
    WAITING = "waiting"
    RELAYING = "relaying"
    ACCEPTED = "accepted"
    REFUSED = "refused"


class NotifierPhase(StrEnum):
    READY = "ready"
    RESTING = "resting"
    UNAVAILABLE = "unavailable"
    RETIRED = "retired"


class PushReceipt:
    """Only one fallback may own a pending push, and only its first receipt settles it."""

    def __init__(self, future: asyncio.Future[bool]) -> None:
        self.phase = PushPhase.WAITING
        self.future = future

    def claim_relay(self) -> bool:
        if self.phase is not PushPhase.WAITING:
            return False
        self.phase = PushPhase.RELAYING
        return True

    def settle(self, accepted: bool) -> None:
        if self.phase in (PushPhase.ACCEPTED, PushPhase.REFUSED):
            return
        self.phase = PushPhase.ACCEPTED if accepted else PushPhase.REFUSED
        self.future.set_result(accepted)


def notify_payload(
    severity: Severity, text: str, loud_style: LoudStyle = DEFAULT_LOUD_STYLE
) -> dict[str, Any]:
    if severity is Severity.SILENT:
        return {
            "message": text,
            "data": {
                "push": {"interruption-level": "passive"},
                "channel": "Train updates",
                "importance": "low",
            },
        }
    if loud_style == "time_sensitive":
        return {
            "message": text,
            "data": {
                "push": {"interruption-level": "time-sensitive", "sound": "default"},
                "ttl": 0,
                "priority": "high",
                "channel": "Train alerts",
                "importance": "high",
            },
        }
    if loud_style == "critical":
        return {
            "message": text,
            "data": {
                "push": {
                    "interruption-level": "critical",
                    "sound": {"name": "default", "critical": 1, "volume": 1.0},
                },
                "ttl": 0,
                "priority": "high",
                "channel": "alarm_stream",
            },
        }
    raise ValueError(f"unknown loud style {loud_style!r}, expected one of {LOUD_STYLES}")


ACTION_PREFIX = "TCC_ANSWER"
ARRIVAL_PREFIX = "TCC_ARRIVAL|"
TIMETABLE_PREFIX = "TCC_TIMETABLE|"


def event_data(event: AlertEvent, entry_id: str, device_id: str | None) -> dict[str, Any]:
    """The bus event. A question also carries its id and answer buttons, for an automation
    that shows them (the webhook body stays unchanged)."""
    data = {"config_entry_id": entry_id, "device_id": device_id, **event_fields(event)}
    facts = alert_facts(event)
    if facts.choices:
        data["prompt_id"] = facts.prompt_id
        data["choices"] = [{"answer": a, "label": label} for a, label in facts.choices]
    return data


def answer_actions(event: AlertEvent) -> list[dict[str, str]]:
    """Companion app buttons for a question: TCC_ANSWER|<prompt_id>|<answer>."""
    facts = alert_facts(event)
    if event.kind in (EventKind.TIMETABLE_ADOPTED, EventKind.WORKS_AHEAD) and facts.prompt_id:
        return [{"action": TIMETABLE_PREFIX + facts.prompt_id, "title": "Update timetable"}]
    if event.kind is EventKind.ARRIVAL_PROMPT:
        return [
            {"action": ARRIVAL_PREFIX + facts.prompt_id, "title": "Yes"},
            {
                "action": "URI",
                "title": "Other time",
                "uri": f"/config/integrations/integration/{DOMAIN}",
            },
        ]
    return [
        {"action": f"{ACTION_PREFIX}|{facts.prompt_id}|{a}", "title": label}
        for a, label in facts.choices
    ]


def parse_answer_action(action: object) -> tuple[str, str] | None:
    """(prompt_id, answer) of a companion app button TCC made, else None."""
    parts = action.split("|") if isinstance(action, str) else []
    if len(parts) != 3 or parts[0] != ACTION_PREFIX or not parts[1] or not parts[2]:
        return None
    return parts[1], parts[2]


def mobile_target(hass: HomeAssistant, service: str) -> str | None:
    """The webhook id HA's own mobile_app service would deliver to, from its service-to-target
    map, so colliding device-name slugs resolve to the same phone HA picks (the last one)."""
    # shortcut: reads mobile_app's internal hass.data layout (HA 2026.10.4), re-check on each HA bump
    data = hass.data.get(MOBILE_APP)
    if not isinstance(data, dict) or (svc := data.get("notify")) is None:
        return None
    targets = getattr(svc, "registered_targets", None)
    entries = data.get("config_entries")
    if not isinstance(targets, dict) or not isinstance(entries, dict):
        return None
    target = targets.get(service)
    return target if isinstance(target, str) and target in entries else None


def registered_phones(hass: HomeAssistant) -> dict[str, tuple[str, str]]:
    data = hass.data.get(MOBILE_APP)
    entries = data.get("config_entries") if isinstance(data, dict) else None
    if not isinstance(entries, dict):
        return {}
    phones = {}
    for service in hass.services.async_services_for_domain("notify"):
        if (
            not service.startswith("mobile_app_")
            or (target := mobile_target(hass, service)) is None
        ):
            continue
        registration = entries.get(target)
        if isinstance(registration, ConfigEntry):
            phones[registration.entry_id] = (target, registration.title)
    return phones


async def async_push(hass: HomeAssistant, service: str, payload: dict[str, Any]) -> bool:
    return (await _push(hass, service, payload))[0]


async def _push(
    hass: HomeAssistant,
    service: str,
    payload: dict[str, Any],
    retired: threading.Event | None = None,
    tasks: set[asyncio.Task[None]] | None = None,
) -> tuple[bool, bool]:
    """Returns (delivered, timed_out)."""
    # a service that is not a mobile_app phone proves nothing about delivery (7.12 rules 5, 16)
    if (webhook_id := mobile_target(hass, service)) is None:
        _LOGGER.warning("notify.%s is not a mobile_app phone; push not sent", service)
        return False, False
    try:
        return await _push_mobile(hass, webhook_id, payload, retired, tasks), False
    # all but the first two: the mobile_app internals _push_mobile uses changed in an HA bump
    except (
        HomeAssistantError,
        TimeoutError,
        AttributeError,
        KeyError,
        TypeError,
        ImportError,
    ) as err:
        _LOGGER.warning("push via notify.%s failed: %s", service, repr(err))
        return False, _timeout(err)


def _timeout(err: BaseException) -> bool:
    """mobile_app re-raises a relay timeout as HomeAssistantError from the TimeoutError."""
    return isinstance(err, TimeoutError) or isinstance(err.__cause__, TimeoutError)


async def _push_mobile(
    hass: HomeAssistant,
    webhook_id: str,
    payload: dict[str, Any],
    retired: threading.Event | None = None,
    tasks: set[asyncio.Task[None]] | None = None,
    allowed: Callable[[], bool] = lambda: True,
) -> bool:
    """mobile_app's own send path, minus its error swallowing: the relay's answer, or the local
    push confirmation, is observed directly; HA's service only logs a refused push. The relay
    fallback runs in a task this push owns: once the push stops waiting (deadline, cancel) its
    pending confirmation is withdrawn and the fallback cancelled, and a retired owner never
    relays."""
    # shortcut: calls mobile_app internals (HA 2026.12.2), re-check on each HA bump
    # imported here: only reached once mobile_app is loaded, which the manifest does not require
    from homeassistant.components.mobile_app import notify as mobile_notify

    if not allowed():
        return False
    data = hass.data[MOBILE_APP]
    entry = data["config_entries"][webhook_id]
    message = {"message": payload["message"], "data": payload.get("data")}
    channel: Any = data["push_channel"].get(webhook_id)  # PushChannel, untyped upstream
    if channel is None or not channel.support_confirm:
        # a local push with no confirmation proves nothing (HA drops it on a closing socket):
        # only the relay's answer counts (7.12 rules 5, 16)
        if "push_url" not in entry.data["app_data"]:
            raise HomeAssistantError(
                f"{entry.title} has no push relay and no confirming local push channel"
            )
        async with asyncio.timeout(NOTIFY_TIMEOUT_S):
            await _relay(mobile_notify, async_get_clientsession(hass), entry, message)
        return True
    return await _push_local(hass, channel, entry, message, mobile_notify, retired, tasks, allowed)


async def _relay(
    mobile_notify: ModuleType, session: ClientSession, entry: ConfigEntry, message: dict[str, Any]
) -> None:
    send = mobile_notify._send_message
    # HA 2026.12 takes the device name and registration where older versions take the entry
    if "registration" in inspect.signature(send).parameters:
        await send(session, entry.title, entry.data, message)
    else:
        await send(session, entry, message)


def _on_confirmation(pending: dict[str, Any], settle: Callable[[bool], None]) -> Callable[[], None]:
    """The phone's confirmation also settles the push; returns HA's own unsubscribe. The
    confirmation is the only caller of this unsubscribe (a failure pops first)."""
    unsub: Callable[[], None] = pending["unsub_scheduled_push_failed"]

    def confirmed() -> None:
        unsub()
        settle(True)

    pending["unsub_scheduled_push_failed"] = confirmed
    return unsub


async def _push_local(
    hass: HomeAssistant,
    channel: Any,  # PushChannel, untyped upstream
    entry: ConfigEntry,
    message: dict[str, Any],
    mobile_notify: ModuleType,
    retired: threading.Event | None,
    tasks: set[asyncio.Task[None]] | None,
    allowed: Callable[[], bool] = lambda: True,
) -> bool:
    """Waits for the phone's confirmation or for HA's fallback through the relay to finish."""
    session = async_get_clientsession(hass)
    done: asyncio.Future[bool] = hass.loop.create_future()
    receipt = PushReceipt(done)
    settle = receipt.settle

    relays: set[asyncio.Task[None]] = set()
    relay_timed_out = False

    async def relay(d: dict[str, Any]) -> None:
        nonlocal relay_timed_out
        ok = False
        try:
            if (retired is not None and retired.is_set()) or not allowed():
                return
            await _relay(mobile_notify, session, entry, d)
            ok = True
        except HomeAssistantError as err:
            relay_timed_out = _timeout(err)
            _LOGGER.warning("remote fallback push to %s failed: %s", entry.title, repr(err))
        finally:
            settle(ok)

    async def fallback(d: dict[str, Any]) -> None:
        # HA calls this from its own timer or channel teardown, independent of our task
        if retired is not None and retired.is_set():
            settle(False)
            return
        if not receipt.claim_relay():
            return
        t = hass.async_create_task(relay(d))
        relays.add(t)
        if tasks is not None:
            tasks.add(t)
            t.add_done_callback(tasks.discard)

    channel.async_send_notification(message, fallback)
    confirm_id = message.get("hass_confirm_id", "")
    pending = channel.pending_confirms.get(confirm_id)
    unsub = None if pending is None else _on_confirmation(pending, settle)
    try:
        # neither a confirmation nor a finished fallback by the deadline: unproven, so not delivered
        async with asyncio.timeout(LOCAL_PUSH_SETTLE_S):
            ok = await asyncio.shield(done)  # a cancel must not mark it settled
    except TimeoutError:
        # raised on, so the caller backs off instead of waiting out the next deadline (rule 12)
        _LOGGER.warning("local push to %s unconfirmed at the deadline", entry.title)
        raise
    finally:
        if not done.done():
            # nobody waits any more: HA must not relay this push later on our behalf
            settle(False)
        if channel.pending_confirms.pop(confirm_id, None) is not None and unsub is not None:
            unsub()
        for t in relays:
            if not t.done():
                t.cancel()
    if not ok and relay_timed_out:
        raise TimeoutError(f"remote fallback push to {entry.title} timed out")
    return ok


class HaNotifier:
    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        service: str,
        loud_style: LoudStyle = DEFAULT_LOUD_STYLE,
        retired: threading.Event | None = None,
        *,
        enabled_entity: str | None = None,
        quiet_entity: str | None = None,
        profile_allowed: Callable[[str], bool] | None = None,
        timetable_actions: bool = True,
    ) -> None:
        self.hass = hass
        self._receipt_target = mobile_target(hass, service)
        # set once the host gives this runtime up: a runtime that outlived its stop never delivers
        self.retired = retired or threading.Event()
        self.entry_id = entry_id
        self.service = service
        self.loud_style = loud_style
        self.enabled_entity = enabled_entity
        self.quiet_entity = quiet_entity
        self._profile_allowed = profile_allowed
        self._timetable_actions = timetable_actions
        self._fired: set[tuple[str, Direction | None, str, Severity, Any]] = set()
        # this notifier's work on hass.loop (sends and relay fallbacks), cancelled on unload
        self._tasks: set[asyncio.Task[None]] = set()
        self._timed_out_at: float | None = None

    @property
    def paused(self) -> bool:
        """Read on HA's loop; missing or unknown controls leave safety warnings enabled."""
        state = self.hass.states.get(self.enabled_entity) if self.enabled_entity else None
        return state is not None and state.state == "off"

    @property
    def quiet(self) -> bool:
        state = self.hass.states.get(self.quiet_entity) if self.quiet_entity else None
        return state is not None and state.state == "on"

    @property
    def available(self) -> bool:
        """Read on HA's loop without sending a message or changing recipient identity."""
        return self.phase in (NotifierPhase.READY, NotifierPhase.RESTING)

    @property
    def phase(self) -> NotifierPhase:
        if self.retired.is_set():
            return NotifierPhase.RETIRED
        if (
            self._receipt_target is None
            or mobile_target(self.hass, self.service) != self._receipt_target
            or not self.hass.services.has_service("notify", self.service)
        ):
            return NotifierPhase.UNAVAILABLE
        if (
            self._timed_out_at is not None
            and time.monotonic() - self._timed_out_at < NOTIFY_BACKOFF_S
        ):
            return NotifierPhase.RESTING
        return NotifierPhase.READY

    @property
    def destination_id(self) -> str | None:
        target = self._receipt_target
        if target is None:
            return None
        return "ha-mobile:" + hashlib.sha256(f"{self.entry_id}:{target}".encode()).hexdigest()

    def action_recipient(self, event: Event) -> str | None:
        target = mobile_target(self.hass, self.service)
        if (
            target is None
            or target != self._receipt_target
            or event.origin is not EventOrigin.remote
        ):
            return None
        registration = self.hass.data[MOBILE_APP]["config_entries"][target]
        user = registration.data.get("user_id")
        if user is None or event.context.user_id != user:
            return None
        # The iOS action does not include a device ID. Its random action key goes only to
        # this registration's push, and the webhook supplies the authenticated HA user.
        device = event.data.get("device_id")
        if device is not None:
            registered = dr.async_get(self.hass).async_get_device(
                identifiers={(MOBILE_APP, registration.data.get("device_id"))}
            )
            if device != registration.data.get("device_id") and (
                registered is None or device != registered.id
            ):
                return None
        return self.destination_id

    @property
    def wake_destination(self) -> str | None:
        if self.loud_style != "critical" or self.retired.is_set():
            return None
        return self.destination_id

    def _wake_allowed(self) -> bool:
        return (
            self.wake_destination is not None
            and not self.paused
            and not self.quiet
            and self.phase is NotifierPhase.READY
        )

    async def wake_ready(self) -> bool:
        async def check() -> bool:
            return self._wake_allowed()

        try:
            async with asyncio.timeout(NOTIFY_TIMEOUT_S):
                return await asyncio.wrap_future(
                    asyncio.run_coroutine_threadsafe(check(), self.hass.loop)
                )
        except TimeoutError:
            return False

    async def send(self, event: AlertEvent) -> bool:
        """Runs on the runtime thread; the work happens on `hass.loop`."""
        if self.retired.is_set():
            if event.kind is EventKind.WAKE_ALARM:
                raise NotificationPaused
            return False
        try:
            async with asyncio.timeout(NOTIFY_TIMEOUT_S + LOCAL_PUSH_SETTLE_S + 5):
                return await asyncio.wrap_future(
                    asyncio.run_coroutine_threadsafe(self._send(event), self.hass.loop)
                )
        except TimeoutError:
            self._timed_out_at = time.monotonic()  # hass never answered: back off too
            return False

    async def send_partner_eta(self, phone: str, text: str, permitted: Callable[[], bool]) -> None:
        async def push() -> None:
            registered = registered_phones(self.hass).get(phone)
            if registered is None or registered[0] == self._receipt_target:
                return
            target, _ = registered

            def allowed() -> bool:
                return (
                    not self.retired.is_set()
                    and not self.paused
                    and not self.quiet
                    and registered_phones(self.hass).get(phone) == registered
                    and target != mobile_target(self.hass, self.service)
                    and permitted()
                )

            task = cast("asyncio.Task[None]", asyncio.current_task())
            self._tasks.add(task)
            try:
                await _push_mobile(
                    self.hass,
                    target,
                    notify_payload(Severity.SILENT, text),
                    self.retired,
                    self._tasks,
                    allowed,
                )
            except (
                HomeAssistantError,
                TimeoutError,
                AttributeError,
                KeyError,
                TypeError,
                ImportError,
            ) as err:
                _LOGGER.warning(
                    "Partner arrival estimate could not be delivered (%s)", type(err).__name__
                )
            finally:
                self._tasks.discard(task)

        if not self.retired.is_set():
            await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(push(), self.hass.loop))

    async def async_stop(self) -> None:
        """On hass.loop, once `retired` is set: cancels and awaits this notifier's sends and
        fallbacks, so nothing reaches the phone after unload."""
        self.retired.set()
        tasks = list(self._tasks)
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _send(self, event: AlertEvent) -> bool:
        if self.retired.is_set():
            if event.kind is EventKind.WAKE_ALARM:
                raise NotificationPaused
            return False
        me = cast("asyncio.Task[None]", asyncio.current_task())
        self._tasks.add(me)
        try:
            return await self._deliver(event)
        finally:
            self._tasks.discard(me)

    async def _deliver(self, event: AlertEvent) -> bool:
        if self.paused or (
            event.profile_id
            and self._profile_allowed is not None
            and not self._profile_allowed(event.profile_id)
        ):
            raise NotificationPaused
        if event.kind is EventKind.WAKE_ALARM and not self._wake_allowed():
            raise NotificationPaused
        if event.kind in (EventKind.DISRUPTION, EventKind.DISRUPTION_CLEARED) and (
            mobile_target(self.hass, self.service) != self._receipt_target
        ):
            return False  # A remapped service needs a new runtime and its own receipt identity.
        # the key names neither profile nor direction: two profiles on one train are two facts
        fact = (event.profile_id, event.direction, event.key, event.severity, event.created_at)
        if event.kind is not EventKind.ARRIVAL_PROMPT and fact not in self._fired:
            # shortcut: bounded by clearing, a repeat bus event after 1000 facts is harmless
            if len(self._fired) > _MEMORY_CAP:
                self._fired.clear()
            self._fired.add(fact)
            device = dr.async_get(self.hass).async_get_device_by_identifier(
                (DOMAIN, event.profile_id), self.entry_id
            )
            self.hass.bus.async_fire(
                EVENT_ALERT, event_data(event, self.entry_id, device.id if device else None)
            )
        if self.phase is not NotifierPhase.READY:
            if event.kind is EventKind.ARRIVAL_PROMPT:
                raise NotificationPaused
            return False
        severity = Severity.SILENT if self.quiet else event.severity
        payload = notify_payload(severity, event.text, self.loud_style)
        actions: list[dict[str, Any]] = [
            action
            for action in answer_actions(event)
            if self._timetable_actions or not action["action"].startswith(TIMETABLE_PREFIX)
        ]
        if maps := alert_facts(event).navigation:
            actions.extend(
                {"action": "URI", "title": label, "uri": url}
                for label, url in zip(MAP_LABELS, maps, strict=True)
            )
        if actions:
            payload["data"]["actions"] = actions
        # Retries replace the same displayed alert, including after a runtime restart.
        identity = (
            self.entry_id,
            event.profile_id,
            event.direction,
            event.key,
            event.severity,
            to_utc(event.created_at).isoformat(),
        )
        payload["data"]["tag"] = (
            "tcc_"
            + hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()[:60]
        )
        ok, timed_out = await _push(self.hass, self.service, payload, self.retired, self._tasks)
        if timed_out:
            self._timed_out_at = time.monotonic()  # the wait itself must not eat the back-off
        return ok
