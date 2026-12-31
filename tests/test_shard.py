from types import SimpleNamespace

import pytest
from shard import pytest_collection_modifyitems as split

CONFIG = SimpleNamespace(
    hook=SimpleNamespace(pytest_deselected=lambda items: None),
    option=SimpleNamespace(collectonly=False),
)


def test_every_test_runs_in_exactly_one_part(monkeypatch):
    ran = []
    for index in range(4):
        monkeypatch.setenv("TEST_SHARD", f"{index}/4")
        items = list(range(10))
        split(CONFIG, items)
        ran += items
    assert sorted(ran) == list(range(10))


def test_a_part_that_does_not_exist_is_refused(monkeypatch):
    monkeypatch.setenv("TEST_SHARD", "4/4")
    with pytest.raises(pytest.UsageError):
        split(CONFIG, [1, 2])


def test_without_the_setting_everything_runs(monkeypatch):
    monkeypatch.delenv("TEST_SHARD", raising=False)
    items = [1, 2, 3]
    split(CONFIG, items)
    assert items == [1, 2, 3]
