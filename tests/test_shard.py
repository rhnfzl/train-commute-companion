from types import SimpleNamespace

import pytest
from shard import pytest_collection_modifyitems as split


class Item:
    def __init__(self, name, longest=False):
        self.name, self.longest = name, longest

    def get_closest_marker(self, name):
        return self if self.longest and name == "longest" else None


def names(items):
    return [item.name for item in items]


CONFIG = SimpleNamespace(
    hook=SimpleNamespace(pytest_deselected=lambda items: None),
    option=SimpleNamespace(collectonly=False),
)


def test_every_test_runs_in_exactly_one_part(monkeypatch):
    ran = []
    for index in range(4):
        monkeypatch.setenv("TEST_SHARD", f"{index}/4")
        items = [Item(n) for n in range(10)]
        split(CONFIG, items)
        ran += names(items)
    assert sorted(ran) == list(range(10))


def test_a_part_that_does_not_exist_is_refused(monkeypatch):
    monkeypatch.setenv("TEST_SHARD", "4/4")
    with pytest.raises(pytest.UsageError):
        split(CONFIG, [Item(1), Item(2)])


def test_without_the_setting_everything_runs(monkeypatch):
    monkeypatch.delenv("TEST_SHARD", raising=False)
    items = [Item(1), Item(2), Item(3)]
    split(CONFIG, items)
    assert names(items) == [1, 2, 3]


def test_the_longest_tests_start_first_in_different_parts(monkeypatch):
    firsts = []
    for index in range(2):
        monkeypatch.setenv("TEST_SHARD", f"{index}/2")
        items = [Item(1), Item(2), Item(3, longest=True), Item(4, longest=True)]
        split(CONFIG, items)
        firsts.append(items[0].name)
    assert firsts == [3, 4]
