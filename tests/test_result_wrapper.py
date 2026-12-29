from types import SimpleNamespace

import pytest
from dcc_mcp_core.runtime.postcondition import (
    POSTCONDITION_SCHEMA_VERSION,
    UNVERIFIED_FAIL,
    UNVERIFIED_WARN,
)

from dcc_mcp_freecad.__version__ import __version__
from dcc_mcp_freecad.bridge import WriteVerificationError as BridgeWriteVerificationError
from dcc_mcp_freecad.skill_tools import bridge_main, snapshot_main
from dcc_mcp_freecad.write_contract import WriteVerificationError as ContractWriteVerificationError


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


def test_bridge_main_attaches_postcondition_on_write_verification_error(monkeypatch):
    def _fail(**_):
        raise BridgeWriteVerificationError(
            {
                "tool": "model.update_primitive",
                "check": "dimension.Length",
                "expected": 84.0,
                "actual": 80.0,
                "host_version": "1.1.4",
            },
            "length mismatch",
        )

    monkeypatch.setattr(
        "dcc_mcp_freecad.skill_tools.get_bridge",
        lambda: SimpleNamespace(update_primitive=_fail),
    )
    result = bridge_main("update_primitive", "Updated")()
    assert result["success"] is False
    assert result["error"] == "WriteVerificationError"
    assert result["context"]["error_type"] == "WriteVerificationError"
    postcondition = result["postcondition"]
    assert postcondition["schema_version"] == POSTCONDITION_SCHEMA_VERSION
    assert postcondition["verified"] is False
    assert postcondition["policy"] == UNVERIFIED_FAIL
    assert postcondition["host_version"] == "1.1.4"
    assert postcondition["adapter_version"] == __version__
    assert postcondition["tool"] == "model.update_primitive"
    assert postcondition["checks"][0]["verified"] is False


def test_snapshot_main_attaches_postcondition_on_write_verification_error(monkeypatch):
    def _fail(**_):
        raise ContractWriteVerificationError(
            tool="document.save_copy",
            check="snapshot.sha256",
            expected="abc",
            actual="def",
            host_version=None,
        )

    monkeypatch.setattr(
        "dcc_mcp_freecad.skill_tools.get_bridge",
        lambda: SimpleNamespace(save_snapshot=_fail),
    )
    result = snapshot_main("save_snapshot", "Saved")()
    assert result["success"] is False
    assert result["error"] == "WriteVerificationError"
    assert result["context"]["error_type"] == "WriteVerificationError"
    postcondition = result["postcondition"]
    assert postcondition["schema_version"] == POSTCONDITION_SCHEMA_VERSION
    assert postcondition["verified"] is False
    assert postcondition["policy"] == UNVERIFIED_FAIL
    assert postcondition["host_version"] == "unavailable"
    assert postcondition["adapter_version"] == __version__
    assert postcondition["tool"] == "document.save_copy"
    assert postcondition["checks"][0]["verified"] is False
