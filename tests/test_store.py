import json
import os
import re
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pytest
from lifecycle_fixtures import (
    L1,
    L2,
    L2X,
    LATER,
    RIDE,
    ans,
    at,
    conn,
    ctx,
    full_state,
    journey,
    poll,
    retained_of,
)

from train_commute_companion import store as store_mod
from train_commute_companion.compensation_state import JourneyRecord, PlannedJourney
from train_commute_companion.history import JourneyHistory
from train_commute_companion.model import (
    AdviceRecord,
    Direction,
    EventKind,
    Obligation,
    OccurrenceKey,
    okey,
)
from train_commute_companion.serde import dumps, encode
from train_commute_companion.state import OccurrenceState
from train_commute_companion.store import VERSION, JsonFileStore, PersistedState, StorageError


def test_corrupt_store_kept_aside_and_reported(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("{not json")
    with pytest.raises(StorageError, match=r"state\.json\.broken-"):
        JsonFileStore(path).load()
    assert not path.exists()
    (kept,) = tmp_path.glob("state.json.broken-*")
    assert kept.read_text() == "{not json"


@pytest.mark.parametrize(
    "text",
    [
        '{"version": 3, "write_counter": 1, "state": {}}',
        '{"version": 1, "write_counter": 1, "state": {"x": 1}}',
        '{"version": 1, "write_counter": 1, "state": {"occurrences": [1]}}',
        "[]",
    ],
)
def test_unknown_version_or_failed_migration_kept_aside(tmp_path, text):
    path = tmp_path / "state.json"
    path.write_text(text)
    with pytest.raises(StorageError, match="broken-"):
        JsonFileStore(path).load()
    assert len(list(tmp_path.glob("state.json.broken-*"))) == 1


def test_failed_write_leaves_old_file(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    store = JsonFileStore(path)
    store.save(full_state())
    before = path.read_bytes()

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(StorageError):
        store.save(replace(full_state(), started_before=False))
    monkeypatch.undo()
    assert path.read_bytes() == before
    assert list(tmp_path.glob("*.new")) == []
    store.save(full_state())  # the failed attempt did not advance the counter


def test_save_load_round_trip(tmp_path):
    path = tmp_path / "state.json"
    JsonFileStore(path).save(full_state())
    assert JsonFileStore(path).load() == full_state()


def test_missing_store_after_marker_is_state_loss(tmp_path):
    path = tmp_path / "state.json"
    JsonFileStore(path).save(full_state())
    path.unlink()
    with pytest.raises(StorageError, match="state lost"):
        JsonFileStore(path).load()


def test_store_detects_external_replace(tmp_path):
    path = tmp_path / "state.json"
    other = tmp_path / "backup.json"
    mine, theirs = JsonFileStore(path), JsonFileStore(other)
    mine.save(full_state())
    theirs.save(full_state())
    theirs.save(full_state())  # a different history: counter 2
    os.replace(other, path)  # user restores a backup while the app runs
    with pytest.raises(StorageError, match="someone else"):
        mine.save(full_state())
    assert JsonFileStore(path).load() == full_state()  # nothing merged, the backup is intact


def test_save_without_loading_an_existing_file_is_refused(tmp_path):
    path = tmp_path / "state.json"
    JsonFileStore(path).save(full_state())
    with pytest.raises(StorageError):
        JsonFileStore(path).save(full_state())


def test_first_install_no_store_no_error(tmp_path):
    store = JsonFileStore(tmp_path / "state.json")
    assert store.load() is None
    store.save(full_state())  # and the first save works


def test_retained_remainder_survives_restart(tmp_path):
    # the lock moved to the 08:25 while the user may be on the 08:12: saved and loaded before a poll
    kept = retained_of(journey([L1, L2], RIDE))
    path = tmp_path / "state.json"
    base = full_state()
    JsonFileStore(path).save(replace(base, occurrences={"k": kept}))
    loaded = JsonFileStore(path).load()
    assert loaded is not None
    s = loaded.occurrences["k"]
    assert s == kept
    a = poll(s, ctx(at("08:16")), ans("AAA", conn(L1, L2X), LATER, when="08:16"))
    assert any("if you are on the 08:12" in e.text for e in a.events)


@pytest.mark.parametrize("damage", ["corrupt", "missing"])
def test_run_fresh_after_storage_error_then_recovers(tmp_path, damage):
    """The caller may run on fresh state after a load error: the next save works and later loads are clean."""
    path = tmp_path / "state.json"
    JsonFileStore(path).save(full_state())
    if damage == "corrupt":
        path.write_text("{not json")
    else:
        path.unlink()
    store = JsonFileStore(path)
    with pytest.raises(StorageError):
        store.load()
    store.save(full_state())  # explicit fresh start, no extra reset of the marker needed
    assert JsonFileStore(path).load() == full_state()


def test_failed_marker_write_commits_nothing(tmp_path, monkeypatch):  # rule 22
    path = tmp_path / "state.json"
    store = JsonFileStore(path)
    store.save(full_state())
    before = path.read_bytes()

    def boom(*a, **k):
        raise OSError("read-only")

    monkeypatch.setattr(Path, "touch", boom)
    with pytest.raises(StorageError):
        store.save(replace(full_state(), started_before=False))
    monkeypatch.undo()
    assert path.read_bytes() == before  # memory and disk agree: the change was not applied
    store.save(full_state())  # the counter did not advance


def test_failed_first_write_is_not_state_loss(tmp_path, monkeypatch):
    path = tmp_path / "state.json"

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(StorageError):
        JsonFileStore(path).save(full_state())
    monkeypatch.undo()
    assert JsonFileStore(path).load() is None  # still a first installation


def _file(path: Path, version: int, st: PersistedState, *, keep_delivered: bool = True) -> None:
    raw = encode(st)
    if not keep_delivered:
        for s in raw["occurrences"].values():
            del s["advice"]["delivered"]
    path.write_text(json.dumps({"version": version, "write_counter": 1, "state": raw}))


def _leave_now(o: Obligation, s: OccurrenceState) -> Obligation:
    """`o` as the LEAVE_NOW still owed for the advice of `s`, with a frozen expiry."""
    assert s.advice is not None
    e = replace(
        o.event,
        kind=EventKind.LEAVE_NOW,
        train=s.advice.advised_train,
        created_at=s.advice.sent_at,
    )
    return replace(o, event=e, occurrence=s.key, expires_at=s.advice.sent_at)


def _owing(st: PersistedState) -> PersistedState:
    """`st` with one occurrence whose advice was told by its record but whose LEAVE_NOW is owed,
    and two obligations sharing an id."""
    s = next(iter(st.occurrences.values()))
    o = _leave_now(st.obligations[0], s)
    twin = replace(o, event=replace(o.event, profile_id="other"), expires_at=None)
    return replace(st, occurrences={okey(s.key): s}, obligations=(o, twin))


def test_v1_file_with_no_delivered_reads_as_told(tmp_path):
    path = tmp_path / "state.json"
    _file(path, 1, full_state(), keep_delivered=False)
    assert JsonFileStore(path).load() == full_state()  # told: full_state's record is


def test_v1_file_is_brought_into_the_current_model(tmp_path):
    path = tmp_path / "state.json"
    _file(path, 1, _owing(full_state()), keep_delivered=False)
    got = JsonFileStore(path).load()
    a = next(iter(got.occurrences.values())).advice
    assert isinstance(a, AdviceRecord) and a.delivered is False  # its LEAVE_NOW is still owed
    assert [o.expires_at for o in got.obligations] == [None, None]
    assert len({o.id for o in got.obligations}) == 2


def test_current_file_is_read_as_written_and_a_v1_file_is_written_back_current(tmp_path):
    path = tmp_path / "state.json"
    st = _owing(full_state())
    _file(path, VERSION, st)
    assert JsonFileStore(path).load() == st
    _file(path, 1, st)
    store = JsonFileStore(path)
    store.save(store.load())
    assert json.loads(path.read_text())["version"] == VERSION


def test_current_file_without_delivered_is_kept_aside(tmp_path):
    path = tmp_path / "state.json"
    _file(path, VERSION, full_state(), keep_delivered=False)
    with pytest.raises(StorageError, match="broken-"):
        JsonFileStore(path).load()


@pytest.mark.parametrize(
    "text, reason",
    [
        ("[1]", "unknown version [1]"),
        ("null", "unknown version None"),
        ("1", "unknown version 1"),
        ('{"version": 3}', "unknown version 3"),
        ('{"write_counter": 1, "state": {}}', "unknown version None"),
    ],
)
def test_a_file_of_no_known_version_is_set_aside_saying_so(tmp_path, text, reason):
    path = tmp_path / "state.json"
    path.write_text(text)
    with pytest.raises(StorageError, match=re.escape(f"migrated ({reason})")):
        JsonFileStore(path).load()
    assert not path.exists()


def test_too_deep_or_out_of_range_store_kept_aside(tmp_path):
    raw = encode(full_state())
    raw["webhook_down"] = {"u": "0001-01-01T00:00:00+14:00"}
    near_edge = {**raw, "webhook_down": {"u": "9999-12-31T22:30:00+00:00"}}
    for text in (
        "[" * 100_000,
        json.dumps({"version": VERSION, "write_counter": 1, "state": raw}),
        json.dumps({"version": VERSION, "write_counter": 1, "state": near_edge}),
    ):
        path = tmp_path / "state.json"
        path.write_text(text)
        with pytest.raises(StorageError, match="broken-"):
            JsonFileStore(path).load()
        assert not path.exists()


def test_unchanged_trips_are_not_encoded_again(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    store = JsonFileStore(path)
    day = OccurrenceKey("p1", Direction.OUTBOUND, date(2026, 10, 27))
    trips = {
        okey(k): (
            JourneyHistory(k, None, None, at("09:05"), False, False, False),
            JourneyRecord(k, "RTD", PlannedJourney("RTD", at("08:12"), at("09:03"), "ns"), 1),
        )
        for k in (replace(day, service_date=day.service_date - timedelta(days=i)) for i in range(3))
    }
    state = replace(
        full_state(),
        commute_history={k: h for k, (h, _) in trips.items()},
        journey_records={k: r for k, (_, r) in trips.items()},
    )
    encoded = []

    def counted(x):
        encoded.append(x)
        return dumps(x)

    monkeypatch.setattr(store_mod, "dumps", counted)

    def saved(s, counter):
        encoded.clear()
        store.save(s)
        envelope = {"version": VERSION, "write_counter": counter, "state": encode(s)}
        assert path.read_text() == json.dumps(envelope, sort_keys=True)
        return [x for x in encoded if isinstance(x, (JourneyHistory, JourneyRecord))]

    assert len(saved(state, 1)) == 6
    assert saved(replace(state, started_before=False), 2) == []
    changed = replace(state.journey_records[okey(day)], revision=1)
    state = replace(state, journey_records={**state.journey_records, okey(day): changed})
    assert saved(state, 3) == [changed]
    assert saved(replace(state, commute_history={}, journey_records={}), 4) == []
    assert len(saved(state, 5)) == 6  # rows that left the state are not kept
    for row in (changed, *state.commute_history.values()):
        hash(row)  # kept text is safe only while a row holds nothing that can change


def test_a_file_put_back_after_a_failed_load_is_still_a_conflict(tmp_path):
    path = tmp_path / "state.json"
    store = JsonFileStore(path)
    store.save(full_state())
    raw = path.read_bytes()
    path.unlink()
    with pytest.raises(StorageError, match="state lost"):
        store.load()
    path.write_bytes(raw)
    with pytest.raises(StorageError, match="changed by someone else"):
        store.save(full_state())
    assert path.read_bytes() == raw


def test_a_new_trip_never_gets_the_text_of_one_that_is_gone(tmp_path):
    path = tmp_path / "state.json"
    store = JsonFileStore(path)
    for i in range(50):  # a freed row's id soon belongs to a new row
        key = OccurrenceKey(f'"p\\{i}é', Direction.RETURN, date(2026, 10, 27))
        state = replace(
            full_state(),
            commute_history={okey(key): JourneyHistory(key, None, None, None, True, False, False)},
        )
        store.save(state)
        assert json.loads(path.read_bytes())["state"] == encode(state)
        del state


@pytest.mark.parametrize("reopened", [False, True])
def test_a_file_deleted_under_the_store_is_a_conflict(tmp_path, reopened):
    path = tmp_path / "state.json"
    store = JsonFileStore(path)
    store.save(full_state())
    if reopened:
        store = JsonFileStore(path)
        store.load()
    path.unlink()
    with pytest.raises(StorageError, match="changed by someone else"):
        store.save(full_state())
    assert not path.exists()
