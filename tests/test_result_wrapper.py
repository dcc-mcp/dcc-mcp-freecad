from types import SimpleNamespace

import pytest
from dcc_mcp_core.runtime.postcondition import POSTCONDITION_SCHEMA_VERSION, UNVERIFIED_WARN

from dcc_mcp_freecad.__version__ import __version__
from dcc_mcp_freecad.skill_tools import bridge_main


@pytest.mark.parametrize("checks", [[], ["dimensions", "placement", "shape_validity"]])
def test_native_check_list_does_not_collide_with_core_boolean(checks, monkeypatch):
    payload = {"verified": checks, "object": {"name": "Part"}}
    monkeypatch.setattr(
        "dcc_mcp_freecad.skill_tools.get_bridge",
        lambda: SimpleNamespace(add_primitive=lambda **_: payload),
    )
    result = bridge_main("add_primitive", "Part created")()
    assert result["success"] is True
    assert result["context"]["verified_checks"] == checks
    postcondition = result["postcondition"]
    assert postcondition["schema_version"] == POSTCONDITION_SCHEMA_VERSION
    assert postcondition["method"] == "native_document_readback"
    assert postcondition["policy"] == UNVERIFIED_WARN
    assert postcondition["verified"] is bool(checks)
    assert postcondition["host_version"] == "unavailable"
    assert postcondition["adapter_version"] == __version__
    assert isinstance(postcondition["checks"], list) and len(postcondition["checks"]) >= 1
    assert all(isinstance(item, dict) and "verified" in item for item in postcondition["checks"])
    if checks:
        assert [item["method"] for item in postcondition["checks"]] == checks
        assert all(item["verified"] is True for item in postcondition["checks"])
    else:
        assert postcondition["checks"][0]["verified"] is False
    assert payload["verified"] == checks


def test_postcondition_carries_host_version_when_reported(monkeypatch):
    payload = {
        "verified": ["object.exists"],
        "host_version": "1.1.4",
        "object": {"name": "Part"},
    }
    monkeypatch.setattr(
        "dcc_mcp_freecad.skill_tools.get_bridge",
        lambda: SimpleNamespace(add_primitive=lambda **_: payload),
    )
    result = bridge_main("add_primitive", "Part created")()
    assert result["postcondition"]["host_version"] == "1.1.4"
    assert result["postcondition"]["adapter_version"] == __version__
    assert result["postcondition"]["verified"] is True


def test_read_result_does_not_invent_write_verification(monkeypatch):
    monkeypatch.setattr(
        "dcc_mcp_freecad.skill_tools.get_bridge",
        lambda: SimpleNamespace(status=lambda **_: {"ready": True}),
    )
    result = bridge_main("status", "Status")()
    assert result["context"]["ready"] is True
    assert "postcondition" not in result
