from collections.abc import AsyncIterator

import freezegun
import ha_rig
import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from shard import pytest_collection_modifyitems  # noqa: F401

# Bind `custom_components` to this repo first: the phcc test config folder ships its own regular
# `custom_components` package that would otherwise shadow ours and hide the integration.
import custom_components.train_commute_companion  # noqa: F401
from custom_components.train_commute_companion.const import DOMAIN


@pytest.fixture
def hass_config_dir(tmp_path) -> str:
    """Profile and state files must not be shared by test instances or pytest processes."""
    return str(tmp_path)


async def unload_entries(hass: HomeAssistant) -> None:
    # twice: unloading cancels work a failed test left waiting, and a saved options form can still
    # be reloading the entry, which loads it again
    for _ in range(2):
        for entry in hass.config_entries.async_entries(DOMAIN):
            if entry.state in (ConfigEntryState.LOADED, ConfigEntryState.SETUP_RETRY):
                await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


@pytest.fixture(autouse=True)
async def auto_enable_custom_integrations(
    hass: HomeAssistant, enable_custom_integrations: None
) -> AsyncIterator[None]:
    """Unloads what the test set up: a runtime thread left behind fails whichever test runs next."""
    yield
    await unload_entries(hass)


@pytest.fixture
async def tcc_freezer(hass: HomeAssistant) -> AsyncIterator[FrozenDateTimeFactory]:
    """Opt-in (never autouse). Plain phcc `freezer` also freezes the monotonic time asyncio timers
    read, so the runtime loop's sleeps and timeouts never fire; real_asyncio keeps them real. The
    core is ignored: patched `date` names break its serde type checks, and it reads no wall clock.
    Unloads every entry of the test at the end, so no runtime thread lingers."""
    ha_rig.PATCH = pytest.MonkeyPatch()
    try:
        with freezegun.freeze_time(
            real_asyncio=True, ignore=["train_commute_companion"]
        ) as freezer:
            ha_rig.FREEZER = freezer
            yield freezer
        await unload_entries(hass)
    finally:
        ha_rig.PATCH.undo()
        ha_rig.FREEZER = ha_rig.PATCH = None
