"""Regression tests for the device-registry lookup fix (R7).

Home Assistant deprecated ``device_registry.async_get_device`` (removed in
2027.8.0) because identifiers and connections are no longer guaranteed
unique across config entries. Asset Intelligence replaced all call sites
with the config-entry-scoped ``async_get_device_by_identifier``, sourcing
the owning config entry from existing, already-authoritative context
(``self.config_entry`` on the coordinator, auto-populated by Home
Assistant's ``current_entry`` context var when the coordinator is
constructed during that entry's setup) rather than guessing the first
config entry. These tests exercise the *supported* API directly (never the
deprecated one) and confirm the lookup, missing-device handling, and
asset/device relationship behavior are all preserved.
"""
from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from custom_components.asset_intelligence.__init__ import _apply_explicit_registry_updates
from custom_components.asset_intelligence import coordinator as ai_coordinator
from custom_components.asset_intelligence.const import DOMAIN
from custom_components.asset_intelligence.coordinator import AssetIntelligenceCoordinator


def _fake_device_registry(device=None):
    return SimpleNamespace(
        async_get_device_by_identifier=MagicMock(return_value=device),
        # The deprecated method must never be called by the fixed code.
        async_get_device=MagicMock(
            side_effect=AssertionError("deprecated async_get_device must not be called")
        ),
        async_update_device=MagicMock(),
        async_get_or_create=MagicMock(
            side_effect=AssertionError("lookup must never create a device")
        ),
    )


@contextmanager
def _patch_dr(registry):
    with patch.object(ai_coordinator.dr, "async_get", return_value=registry):
        yield


@contextmanager
def _patch_er(entity_registry):
    with patch.object(ai_coordinator.er, "async_get", return_value=entity_registry):
        yield


# ---------------------------------------------------------------------------
# Coordinator instance methods: self.config_entry is already authoritative
# (bypass DataUpdateCoordinator.__init__; these methods only touch
# self.hass/self.config_entry, both set directly below).
# ---------------------------------------------------------------------------


def _bare_coordinator(entry_id: str | None) -> AssetIntelligenceCoordinator:
    coordinator = object.__new__(AssetIntelligenceCoordinator)
    coordinator.hass = SimpleNamespace()
    coordinator.config_entry = SimpleNamespace(entry_id=entry_id) if entry_id else None
    return coordinator


def test_get_device_area_id_preserves_asset_device_relationship():
    device = SimpleNamespace(id="device_1", area_id="primary_bedroom")
    registry = _fake_device_registry(device=device)
    coordinator = _bare_coordinator("entry_1")

    with _patch_dr(registry):
        area_id = coordinator._get_device_area_id("asset_1")

    assert area_id == "primary_bedroom"
    registry.async_get_device_by_identifier.assert_called_once_with(
        (DOMAIN, "asset_1"), "entry_1"
    )


def test_get_device_area_id_returns_none_for_missing_device():
    registry = _fake_device_registry(device=None)
    coordinator = _bare_coordinator("entry_1")

    with _patch_dr(registry):
        area_id = coordinator._get_device_area_id("asset_missing")

    assert area_id is None


def test_get_device_area_id_returns_none_without_config_entry():
    # Defensive-only path: should not happen in production (the coordinator
    # is always constructed during its entry's setup), but must not raise.
    registry = _fake_device_registry(device=SimpleNamespace(id="device_1", area_id="den"))
    coordinator = _bare_coordinator(None)

    with _patch_dr(registry):
        area_id = coordinator._get_device_area_id("asset_1")

    assert area_id is None
    registry.async_get_device_by_identifier.assert_not_called()


def test_get_registry_labels_returns_device_labels_without_duplication():
    device = SimpleNamespace(id="device_1", labels={"Asset", "Electronics"})
    registry = _fake_device_registry(device=device)
    entity_registry = SimpleNamespace(async_get_entity_id=MagicMock(return_value=None))
    coordinator = _bare_coordinator("entry_1")

    with _patch_dr(registry), _patch_er(entity_registry):
        labels = coordinator._get_registry_labels("asset_1")

    assert labels == ["Asset", "Electronics"]
    # Read-only lookup: never mutates or creates registry entries.
    registry.async_update_device.assert_not_called()
    registry.async_get_or_create.assert_not_called()


def test_get_registry_labels_handles_missing_device_without_error():
    registry = _fake_device_registry(device=None)
    entity_registry = SimpleNamespace(async_get_entity_id=MagicMock(return_value=None))
    coordinator = _bare_coordinator("entry_1")

    with _patch_dr(registry), _patch_er(entity_registry):
        labels = coordinator._get_registry_labels("asset_missing")

    assert labels == []


def test_resolve_runtime_area_id_falls_back_to_linked_device():
    linked_device = SimpleNamespace(id="device_2", area_id="guest_bedroom")

    def _lookup(identifier, entry_id):
        # No device registered directly under the asset's own identifier;
        # only the explicitly linked device resolves.
        return linked_device if identifier == (DOMAIN, "device_2") else None

    registry = SimpleNamespace(
        async_get_device_by_identifier=MagicMock(side_effect=_lookup),
        async_get_device=MagicMock(
            side_effect=AssertionError("deprecated async_get_device must not be called")
        ),
    )
    coordinator = _bare_coordinator("entry_1")
    coordinator.store = SimpleNamespace(
        get=MagicMock(return_value={"links": {"device_id": "device_2"}})
    )

    with _patch_dr(registry):
        area_id = coordinator._resolve_runtime_area_id("asset_1")

    assert area_id == "guest_bedroom"
    registry.async_get_device_by_identifier.assert_any_call((DOMAIN, "asset_1"), "entry_1")
    registry.async_get_device_by_identifier.assert_called_with((DOMAIN, "device_2"), "entry_1")


# ---------------------------------------------------------------------------
# __init__.py call sites: the owning config entry is resolved from the
# already-running runtime's coordinator (_get_runtime(hass)["coordinator"]),
# reusing the pre-existing _get_runtime helper rather than a new helper or
# a blind hass.config_entries.async_entries(DOMAIN)[0] discovery.
# ---------------------------------------------------------------------------


def _fake_hass_with_runtime(entry_id: str | None, fake_coordinator=None) -> SimpleNamespace:
    coordinator = fake_coordinator or SimpleNamespace(
        config_entry=SimpleNamespace(entry_id=entry_id) if entry_id else None
    )
    runtime_entry = SimpleNamespace(
        runtime_data={"store": SimpleNamespace(), "coordinator": coordinator}
    )
    return SimpleNamespace(
        config_entries=SimpleNamespace(async_entries=MagicMock(return_value=[runtime_entry]))
    )


@contextmanager
def _patch_init_dr(registry):
    with patch("custom_components.asset_intelligence.__init__.dr.async_get", return_value=registry):
        yield


@contextmanager
def _patch_init_er(entity_registry):
    with patch("custom_components.asset_intelligence.__init__.er.async_get", return_value=entity_registry):
        yield


def test_apply_explicit_registry_updates_updates_existing_device_only():
    device = SimpleNamespace(id="device_1", area_id="den", labels=set())
    registry = _fake_device_registry(device=device)
    entity_registry = SimpleNamespace(async_get_entity_id=MagicMock(return_value=None))
    hass = _fake_hass_with_runtime("entry_1")

    with _patch_init_dr(registry), _patch_init_er(entity_registry):
        changed = _apply_explicit_registry_updates(
            hass, asset_id="asset_1", area_id="kitchen", labels=None
        )

    assert changed is True
    registry.async_get_device_by_identifier.assert_called_once_with(
        (DOMAIN, "asset_1"), "entry_1"
    )
    registry.async_update_device.assert_called_once_with("device_1", area_id="kitchen")
    registry.async_get_or_create.assert_not_called()


def test_apply_explicit_registry_updates_missing_device_is_noop():
    registry = _fake_device_registry(device=None)
    entity_registry = SimpleNamespace(async_get_entity_id=MagicMock(return_value=None))
    hass = _fake_hass_with_runtime("entry_1")

    with _patch_init_dr(registry), _patch_init_er(entity_registry):
        changed = _apply_explicit_registry_updates(
            hass, asset_id="asset_missing", area_id="kitchen", labels=None
        )

    assert changed is False
    registry.async_update_device.assert_not_called()
    registry.async_get_or_create.assert_not_called()


def test_apply_explicit_registry_updates_without_config_entry_is_noop():
    registry = _fake_device_registry(device=SimpleNamespace(id="device_1", area_id="den"))
    entity_registry = SimpleNamespace(async_get_entity_id=MagicMock(return_value=None))
    hass = _fake_hass_with_runtime(None)

    with _patch_init_dr(registry), _patch_init_er(entity_registry):
        changed = _apply_explicit_registry_updates(
            hass, asset_id="asset_1", area_id="kitchen", labels=None
        )

    assert changed is False
    registry.async_get_device_by_identifier.assert_not_called()
    registry.async_update_device.assert_not_called()
