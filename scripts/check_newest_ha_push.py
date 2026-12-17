"""Sends one fake push through the installed Home Assistant's own mobile_app relay code.

The HA test package can lag months behind, so the nightly job runs this on the newest release.
"""

import asyncio
from types import SimpleNamespace
from typing import Any

import homeassistant.const
from homeassistant.components.mobile_app import notify as mobile_notify

from custom_components.train_commute_companion.notifier import _relay


class Session:
    def __init__(self) -> None:
        self.posts: list[tuple[str, dict[str, Any]]] = []

    async def post(self, url: str, json: dict[str, Any]) -> SimpleNamespace:
        self.posts.append((url, json))

        async def body() -> dict[str, Any]:
            return {}

        return SimpleNamespace(status=201, json=body)


session = Session()
entry = SimpleNamespace(
    title="Phone",
    data={
        "app_id": "app",
        "app_version": "1",
        "webhook_id": "hook",
        "app_data": {"push_url": "https://relay.invalid", "push_token": "token"},
    },
)
asyncio.run(_relay(mobile_notify, session, entry, {"message": "x"}))  # type: ignore[arg-type]
((url, sent),) = session.posts
assert url == "https://relay.invalid" and sent["message"] == "x" and sent["push_token"] == "token"
print(f"push accepted by Home Assistant {homeassistant.const.__version__}")
