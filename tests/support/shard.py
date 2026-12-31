"""Run one part of a test suite: TEST_SHARD="1/4" keeps the second of four equal parts."""

import os

import pytest


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    # a test compares its own list with --collect-only, so that always shows every test
    if config.option.collectonly or not (shard := os.environ.get("TEST_SHARD")):
        return
    index, total = map(int, shard.split("/"))
    if not 0 <= index < total:
        raise pytest.UsageError(f"TEST_SHARD={shard}: the first number starts at 0")
    # every total-th test, so the slow cases of one file spread over all parts
    config.hook.pytest_deselected(items=[x for i, x in enumerate(items) if i % total != index])
    items[:] = items[index::total]
