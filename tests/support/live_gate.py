"""Pytest plugin: integration tests run only when selected and LEADOPS_LIVE=1 is set.

The default options deselect them with -m 'not integration'. Selecting them with
-m integration is not enough on its own: without LEADOPS_LIVE=1 they are skipped.
"""

import os

import pytest

LIVE_ENV = "LEADOPS_LIVE"


def live_enabled() -> bool:
    return os.environ.get(LIVE_ENV) == "1"


def is_live_test(item: pytest.Item) -> bool:
    return item.get_closest_marker("integration") is not None and live_enabled()


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if live_enabled():
        return
    skip = pytest.mark.skip(reason=f"live test: needs -m integration and {LIVE_ENV}=1")
    for item in items:
        if item.get_closest_marker("integration") is not None:
            item.add_marker(skip)
