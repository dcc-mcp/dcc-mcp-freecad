"""Read-only Path/CAM inspection: pure helpers, bridge contract, and real host.

The failure this file locks down is a "CAM job" inferred from an object name,
or a toolpath summary that reports zero commands because the base operation's
Path was skipped in favour of a dress-up's geometry link. The pure tests build
a minimal stand-in of the FreeCAD Path object graph and assert the exact
operation chain and statistics; the real-host test creates a profile job in a
pinned FreeCAD and proves the same numbers come back with the document byte-for-
byte unchanged.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from dcc_mcp_freecad import path_contract
from dcc_mcp_freecad.bridge import BridgeError, FreecadBridge


class _JobProxy:
    """Stand-in for PathJob.ObjectJob."""


class _DressUpProxy:
    pass


class _Quantity:
    def __init__(self, value):
        self.Value = value


class _Command:
    def __init__(self, name, parameters=None):
        self.Name = name
        self.Parameters = parameters or {}


class _Path:
    def __init__(self, commands):
        self.Commands = list(commands)


class _Object:
    def __init__(self, name, type_id="Path::FeaturePython", proxy=None):
        self.Name = name
        self.Label = name
        self.TypeId = type_id
        self.Proxy = proxy
        self.State = ["Up-to-date"]
        self.Base = None


class _Controller:
    def __init__(self, number):
        self.ToolNumber = number


class _Group:
    def __init__(self, members):
        self.Group = list(members)


class _Document:
    def __init__(self, objects):
        self.Objects = list(objects)


def _job_with_profile():
    controller = _Controller(3)
    base = _Object("Profile", proxy=_DressUpProxy())
    base.ToolController = controller
    base.Path = _Path(
        [
            _Command("(Profile)"),
            _Command("G0", {"Z": 25.0}),
            _Command("G1", {"X": 10.0, "Y": 20.0, "Z": 5.0}),
            _Command("G2", {"X": 30.0, "Y": 20.0, "Z": 5.0}),
        ]
    )
    base.StartDepth = _Quantity(10.0)
    base.FinalDepth = _Quantity(5.0)
    base.Side = "Outside"
    job = _Object("Job", proxy=_JobProxy())
    job.Model = _Group([_Object("Clone")])
    job.Tools = _Group([_Object("TC")])
    job.Operations = _Group([base])
    job.PostProcessor = "linuxcnc"
    return job, base


def test_a_job_is_recognised_by_its_proxy_not_its_name():
    document = _Document([_Object("Job"), _Object("Box")])

    result = path_contract.list_path_jobs(document, _JobProxy)

    assert result == {"jobs": [], "job_count": 0, "truncated": False, "read_only": True}


def test_list_jobs_reports_a_job_with_bounded_toolpath_statistics():
    job, base = _job_with_profile()

    result = path_contract.list_path_jobs(_Document([job]), _JobProxy)

    assert result["job_count"] == 1
    listed = result["jobs"][0]
    assert listed["name"] == "Job"
    assert listed["post_processor"] == "linuxcnc"
    assert listed["models"] == ["Clone"]
    assert listed["tools"] == ["TC"]
    assert listed["operation_count"] == 1
    operation = listed["operations"][0]
    assert operation["chain"] == ["_DressUpProxy"]
    assert operation["path"]["total"] == 4
    assert operation["path"]["rapid"] == 1
    assert operation["path"]["cutting"] == 2
    assert operation["path"]["other"] == 1
    assert operation["path"]["axes"]["x"] == {"min": 10.0, "max": 30.0}
    assert operation["tool_number"] == 3
    assert operation["properties"]["StartDepth"] == 10.0
    assert operation["properties"]["Side"] == "Outside"


def test_a_dress_up_chain_keeps_the_base_operation_path():
    """A dress-up with no ToolController wraps a base op that owns the Path."""
    _, base = _job_with_profile()
    dressup = _Object("Ramp", proxy=_DressUpProxy())
    dressup.Base = (base, ["Face1"])
    job = _Object("Job", proxy=_JobProxy())
    job.Model = _Group([])
    job.Tools = _Group([])
    job.Operations = _Group([dressup])

    listed = path_contract.list_path_jobs(_Document([job]), _JobProxy)["jobs"][0]

    assert listed["operations"][0]["chain"] == ["_DressUpProxy", "_DressUpProxy"]
    assert listed["operations"][0]["path"]["cutting"] == 2


def test_command_statistics_are_bounded_and_flag_truncation():
    commands = [_Command("G1", {"X": float(i), "Y": 1.0, "Z": 2.0}) for i in range(600)]
    path = _Path(commands)
    path.Count = len(commands)

    result = path_contract._command_statistics(path)

    assert result["total"] == path_contract.MAX_COMMANDS
    assert result["total_commands"] == 600
    assert result["truncated"] is True
    assert len(result["sample"]) == 10
    assert result["axes"]["x"] == {"min": 0.0, "max": 499.0}


def test_stats_aggregate_all_jobs_and_report_empty_results():
    job, base = _job_with_profile()
    stats = path_contract.get_path_stats(_Document([job]), job_class=_JobProxy)

    assert stats["job_count"] == 1
    assert stats["operation_count"] == 1
    assert stats["operation_types"] == [{"type": "_DressUpProxy", "count": 1}]
    assert stats["tools"] == [{"tool": "T3", "operations": 1}]
    assert stats["path"]["rapid"] == 1
    assert stats["path"]["cutting"] == 2
    assert stats["read_only"] is True

    missing = path_contract.get_path_stats(_Document([]), job_class=_JobProxy)
    assert missing["job_count"] == 0
    assert missing["jobs"] == []
    assert missing["path"]["total"] == 0
    assert missing["path"]["rapid"] == 0

    filtered = path_contract.get_path_stats(_Document([job]), "Absent", _JobProxy)
    assert filtered["job_count"] == 0


def test_stats_filter_by_job_name_or_label():
    job, base = _job_with_profile()
    job.Label = "Panel job"

    by_name = path_contract.get_path_stats(_Document([job]), "Job", _JobProxy)
    by_label = path_contract.get_path_stats(_Document([job]), "Panel job", _JobProxy)

    assert by_name["path"]["cutting"] == 2
    assert by_label["path"]["cutting"] == 2


# ---------------------------------------------------------------------------
# Bridge contract: the host receives the resolved path and the source is intact.
# ---------------------------------------------------------------------------


class _RecordingBridge(FreecadBridge):
    def __init__(self, root: Path):
        super().__init__(allowed_roots=[root])
        self.executable = "fake-freecadcmd"
        self.calls = []

    def _invoke(self, method, params, timeout_secs=120):
        self.calls.append((method, dict(params)))
        if method == "system.status":
            return {
                "version": "1.1.4",
                "path": {"status": "available", "path_workbench": True, "reason": None},
            }
        if method == "path.list_jobs":
            return {"jobs": [], "job_count": 0, "read_only": True}
        if method == "path.stats":
            return {"jobs": [], "path": {"rapid": 0, "cutting": 0}, "read_only": True}
        return {"object_count": 0}


def _document(tmp_path: Path) -> Path:
    document = tmp_path / "model.FCStd"
    document.write_bytes(b"known-good-fcstd")
    return document


def test_bridge_passes_a_resolved_document_path_and_checks_the_hash(tmp_path: Path):
    bridge = _RecordingBridge(tmp_path)
    document = _document(tmp_path)

    jobs = bridge.list_path_jobs(str(document))
    stats = bridge.path_stats(str(document), job_name="Job")

    assert bridge.calls == [
        ("path.list_jobs", {"document_path": str(document)}),
        ("path.stats", {"document_path": str(document), "job_name": "Job"}),
    ]
    assert jobs["job_count"] == 0
    assert stats["path"]["rapid"] == 0
    assert document.read_bytes() == b"known-good-fcstd"


def test_bridge_refuses_a_document_outside_allowed_roots(tmp_path: Path):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "outside.FCStd"
    outside.write_bytes(b"document")
    bridge = _RecordingBridge(allowed)

    with pytest.raises(BridgeError, match="outside DCC_MCP_FREECAD_ALLOWED_ROOTS"):
        bridge.list_path_jobs(str(outside))
    with pytest.raises(BridgeError, match="outside DCC_MCP_FREECAD_ALLOWED_ROOTS"):
        bridge.path_stats(str(outside))
    assert bridge.calls == []


def test_bridge_detects_a_document_changed_by_an_inspection(tmp_path: Path, monkeypatch):
    """The source-hash guard must fire, not silently return a read result."""
    bridge = _RecordingBridge(tmp_path)
    document = _document(tmp_path)

    def mutating(method, params, timeout_secs=120):
        document.write_bytes(b"mutated")
        return {"jobs": [], "job_count": 0}

    monkeypatch.setattr(bridge, "_invoke", mutating)

    with pytest.raises(BridgeError, match="must not write the document"):
        bridge.list_path_jobs(str(document))


def test_capabilities_report_path_status_from_the_host_probe(tmp_path: Path):
    bridge = _RecordingBridge(tmp_path)

    payload = bridge.capabilities()

    assert "list_path_jobs" in payload["methods"]
    assert "get_path_stats" in payload["methods"]
    assert payload["path"]["status"] == "available"
    assert payload["path"]["path_workbench"] is True

    bridge.executable = None
    unavailable = bridge.capabilities()
    assert unavailable["path"]["status"] == "host_limited"
    assert unavailable["path"]["reason"]


# ---------------------------------------------------------------------------
# Real host: a pinned FreeCAD creates a profile job, and the adapter reads it.
# ---------------------------------------------------------------------------


def _real_freecad() -> str:
    import os

    return os.environ.get("FREECAD_TEST_EXECUTABLE", "")


_SETUP_SCRIPT = """
import FreeCAD as App
import Path.Main.Job as PathJob
import Path.Op.Profile as ProfileOp
doc = App.newDocument("PathFixture")
box = doc.addObject("Part::Box", "Plate")
box.Length = 80; box.Width = 50; box.Height = 20
doc.recompute()
job = doc.addObject("Path::FeaturePython", "Job")
PathJob.ObjectJob(job, [box])
doc.recompute()
op = doc.addObject("Path::FeaturePython", "Profile")
ProfileOp.ObjectProfile(op, "Profile")
op.Base = (job.Model.Group[0], ["Face6"])
op.ToolController = job.Tools.Group[0]
job.Operations.addObject(op)
doc.recompute()
doc.saveAs(%r)
"""


@pytest.mark.freecad
@pytest.mark.skipif(not _real_freecad(), reason="FREECAD_TEST_EXECUTABLE is not set")
def test_real_host_lists_and_summarises_a_profile_job_without_touching_it(tmp_path: Path):
    """The acceptance fixture: a real Path job, read back through the bridge."""
    import subprocess

    executable = _real_freecad()
    document = tmp_path / "path_job.FCStd"
    setup = tmp_path / "setup.py"
    setup.write_text(_SETUP_SCRIPT % str(document), encoding="utf-8")
    subprocess.run([executable, str(setup)], check=True, capture_output=True, timeout=300)

    bridge = FreecadBridge(executable, allowed_roots=[tmp_path])
    before = document.read_bytes()

    jobs = bridge.list_path_jobs(str(document))
    stats = bridge.path_stats(str(document), job_name="Job")

    assert jobs["job_count"] == 1
    listed = jobs["jobs"][0]
    assert listed["name"] == "Job"
    assert listed["operation_count"] == 1
    operation = listed["operations"][0]
    assert operation["chain"] == ["ObjectProfile"]
    assert operation["path"]["cutting"] > 0
    assert operation["tool_number"] == 1
    assert stats["job_count"] == 1
    assert stats["path"]["cutting"] == operation["path"]["cutting"]
    assert stats["operation_types"] == [{"type": "ObjectProfile", "count": 1}]
    assert document.read_bytes() == before, "a read-only inspection must not change the document"


@pytest.mark.freecad
@pytest.mark.skipif(not _real_freecad(), reason="FREECAD_TEST_EXECUTABLE is not set")
def test_real_host_reports_an_empty_result_for_a_document_without_path_jobs(tmp_path: Path):
    import subprocess

    executable = _real_freecad()
    document = tmp_path / "plain.FCStd"
    setup = tmp_path / "setup.py"
    setup.write_text(
        "import FreeCAD as App\n"
        "doc = App.newDocument('Plain')\n"
        "doc.addObject('Part::Box', 'Box')\n"
        "doc.recompute()\n"
        "doc.saveAs(%r)\n" % str(document),
        encoding="utf-8",
    )
    subprocess.run([executable, str(setup)], check=True, capture_output=True, timeout=300)

    bridge = FreecadBridge(executable, allowed_roots=[tmp_path])

    result = bridge.list_path_jobs(str(document))

    assert result["job_count"] == 0
    assert result["jobs"] == []
    assert result["read_only"] is True
