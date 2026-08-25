from __future__ import annotations

from fastsim.api.recording import RECORD_SERVICE_IDS
from fastsim.config.plugin_contract import PLUGIN_PUBLIC_SERVICE_KEYS as CONFIG_SERVICE_KEYS
from fastsim.plugins.spi import PLUGIN_PUBLIC_SERVICE_KEYS as SPI_SERVICE_KEYS
from fastsim.plugins.spi import PluginServiceUnavailableError


def test_record_service_authoring_keys_map_to_frozen_public_ids() -> None:
    expected = {
        "control.audit": "fastsim.control.audit@1",
        "event.subscribe": "fastsim.event.subscribe@1",
        "run.lifecycle": "fastsim.run.lifecycle@1",
        "run.manifest": "fastsim.run.manifest@1",
        "run.output": "fastsim.run.output@1",
    }

    assert dict(RECORD_SERVICE_IDS) == expected
    assert set(expected) <= CONFIG_SERVICE_KEYS
    assert set(expected) <= SPI_SERVICE_KEYS

    for key, service_id in expected.items():
        error = PluginServiceUnavailableError(key, ())
        assert error.requested_service == key
        assert error.service_id == service_id
