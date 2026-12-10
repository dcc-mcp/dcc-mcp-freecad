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

import json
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
    """Stand-in for a native FreeCAD Path.

    A real ``Path`` exposes ``Size`` (an O(1) command count); the ``Commands``
    getter copies every command into a new list. The fixture mirrors both, and
    counts getter reads so a test can prove an oversized path is never copied.
    """

    def __init__(self, commands):
        self._commands = list(commands)
        self.Size = len(self._commands)
        self.commands_reads = 0

    @property
    def Commands(self):
        self.commands_reads += 1
        return list(self._commands)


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

    assert result == {
        "jobs": [],
        "job_count": 0,
        "matched_job_count": 0,
        "truncated": False,
        "read_only": True,
    }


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
    """A dress-up with no Path of its own wraps a base op that owns the Path."""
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


def test_a_dress_up_reports_its_own_modified_path():
    """Dogbone stores its dress-up result on its own Path, not the base's.

    FreeCAD's Dogbone writes the modified toolpath to its own ``Path`` and keeps
    the tool on the underlying operation. Counting the base operation's Path
    would hide the dress-up's extra moves, so the operation in the sequence is
    the source of statistics while the tool is found along the base chain.
    """
    _, base = _job_with_profile()
    base.ToolController = _Controller(3)
    dressup = _Object("Dogbone", proxy=_DressUpProxy())
    dressup.Base = (base, ["Face1"])
    # The dress-up's own Path has more cutting moves than the base operation.
    dressup.Path = _Path(
        [
            _Command("G1", {"X": 1.0}),
            _Command("G1", {"X": 2.0}),
            _Command("G1", {"X": 3.0}),
            _Command("G1", {"X": 4.0}),
            _Command("G1", {"X": 5.0}),
        ]
    )
    job = _Object("Job", proxy=_JobProxy())
    job.Model = _Group([])
    job.Tools = _Group([])
    job.Operations = _Group([dressup])

    listed = path_contract.list_path_jobs(_Document([job]), _JobProxy)["jobs"][0]
    operation = listed["operations"][0]

    assert operation["chain"] == ["_DressUpProxy", "_DressUpProxy"]
    assert operation["path"]["total"] == 5
    assert operation["path"]["cutting"] == 5
    assert operation["tool_number"] == 3

    stats = path_contract.get_path_stats(_Document([job]), job_class=_JobProxy)
    assert stats["path"]["cutting"] == 5
    assert stats["tools"] == [{"tool": "T3", "operations": 1}]


def test_command_statistics_are_bounded_and_flag_truncation():
    commands = [_Command("G1", {"X": float(i), "Y": 1.0, "Z": 2.0}) for i in range(600)]
    path = _Path(commands)

    result = path_contract._command_statistics(path)

    assert result["total"] == path_contract.MAX_COMMANDS
    assert result["total_commands"] == 600  # native Path.Size, not a fixture-only Count
    assert result["truncated"] is True
    assert result["detail_available"] is True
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


def test_a_label_with_spaces_or_unicode_is_accepted():
    """FreeCAD labels are user-facing: spaces and Chinese characters are legal.

    A name filter restricted to identifier characters silently reported such a
    job as absent, so the equality match must work on the raw attribute.
    """
    job, base = _job_with_profile()
    job.Label = "面板 作业 A"

    by_label = path_contract.get_path_stats(_Document([job]), "面板 作业 A", _JobProxy)

    assert by_label["job_count"] == 1
    assert by_label["path"]["cutting"] == 2


def test_job_name_schema_accepts_spaces_and_unicode_but_not_control_characters():
    """The advertised input schema must match what the matcher accepts."""
    import re

    import yaml

    skills = Path(__file__).parents[1] / "src" / "dcc_mcp_freecad" / "skills"
    catalog = yaml.safe_load((skills / "freecad-path" / "tools.yaml").read_text(encoding="utf-8"))
    tools = {tool["name"]: tool for tool in catalog["tools"]}
    pattern = tools["get_path_stats"]["input_schema"]["properties"]["job_name"]["pattern"]

    for value in ("Job", "Panel job", "面板 作业 A"):
        assert re.search(pattern, value), value
    assert not re.search(pattern, "bad\nname")
    assert re.search(pattern, "面板 作业 A") is not None


# ---------------------------------------------------------------------------
# Large-document regressions: filter first, then bound with a global budget.
# ---------------------------------------------------------------------------


def _named_job(name):
    job, _ = _job_with_profile()
    job.Name = name
    job.Label = name
    return job


def test_named_job_beyond_the_job_cap_is_still_found():
    """The 101st job must not look empty just because earlier jobs consumed the cap."""
    jobs = [_named_job("J%d" % index) for index in range(path_contract.MAX_JOBS + 5)]
    target = jobs[path_contract.MAX_JOBS]
    target.Name = "Target"
    target.Label = "Target"

    listing = path_contract.list_path_jobs(_Document(jobs), _JobProxy, job_name="Target")
    stats = path_contract.get_path_stats(_Document(jobs), "Target", _JobProxy)

    assert listing["matched_job_count"] == 1
    assert listing["job_count"] == 1
    assert listing["jobs"][0]["name"] == "Target"
    assert stats["job_count"] == 1
    assert stats["path"]["cutting"] == 2
    assert stats["truncated"] is False


def test_operations_beyond_the_cap_are_reported_as_truncated():
    """Dropping the 201st operation without a flag looked like a complete job."""
    job, base = _job_with_profile()
    extras = []
    for index in range(path_contract.MAX_OPERATIONS + 5):
        op, _ = _job_with_profile()
        op.Name = "Op%d" % index
        extras.append(op)
    job.Operations = _Group(extras)

    listing = path_contract.list_path_jobs(_Document([job]), _JobProxy)
    listed = listing["jobs"][0]
    stats = path_contract.get_path_stats(_Document([job]), job_class=_JobProxy)

    assert listed["operation_count"] == path_contract.MAX_OPERATIONS
    assert listed["matched_operation_count"] == path_contract.MAX_OPERATIONS + 5
    assert listed["truncated"] is True
    assert listing["truncated"] is True  # nested job flag reaches the listing
    assert stats["matched_operation_count"] == path_contract.MAX_OPERATIONS + 5
    assert stats["truncated"] is True


def test_a_large_listing_is_bounded_by_the_global_byte_budget(monkeypatch):
    """Jobs are filtered first, then emitted only while the payload fits.

    The bridge refuses results above 16 MiB; a 33 MiB listing of many Normal
    jobs hit that ceiling even though every individual job was small.
    """
    monkeypatch.setattr(path_contract, "MAX_PAYLOAD_BYTES", 4096)
    jobs = [_named_job("J%d" % index) for index in range(60)]

    result = path_contract.list_path_jobs(_Document(jobs), _JobProxy)

    assert result["matched_job_count"] == 60
    assert 0 < result["job_count"] < 60
    assert result["truncated"] is True
    serialized = sum(len(json.dumps(job)) for job in result["jobs"])
    assert serialized <= 4096


def test_listing_byte_budget_counts_utf8_bytes_not_characters(monkeypatch):
    """CJK labels are three UTF-8 bytes each; the budget must count bytes.

    The bridge rejects a result file above 16 MiB by its on-disk byte size. A
    character count let CJK labels push the real payload well past the limit,
    so the bridge refused the whole result instead of returning a bounded,
    truncated listing.
    """
    monkeypatch.setattr(path_contract, "MAX_PAYLOAD_BYTES", 4096)
    jobs = [_named_job("J%d" % index) for index in range(60)]
    # Near the label cap, a CJK label's UTF-8 size is ~3x its character count,
    # enough that a character budget overruns the real byte budget.
    cjk_label = "面板作业" * 64  # 256 characters, all 3 bytes in UTF-8
    for job in jobs:
        job.Label = cjk_label

    result = path_contract.list_path_jobs(_Document(jobs), _JobProxy)

    assert result["matched_job_count"] == 60
    assert 0 < result["job_count"] < 60
    assert result["truncated"] is True
    serialized = sum(
        len(json.dumps(job, ensure_ascii=False).encode("utf-8")) for job in result["jobs"]
    )
    assert serialized <= 4096


def test_path_truncation_propagates_to_listing_without_job_truncation():
    """A truncated toolpath marks the listing even when no operation was dropped."""
    job, base = _job_with_profile()
    commands = [_Command("G1", {"X": float(i)}) for i in range(path_contract.MAX_COMMANDS + 100)]
    base.Path = _Path(commands)

    listing = path_contract.list_path_jobs(_Document([job]), _JobProxy)
    listed = listing["jobs"][0]

    assert listed["truncated"] is False  # operation cap not reached
    assert listed["operations"][0]["path"]["truncated"] is True
    assert listing["truncated"] is True  # path cap reaches the top level


def test_command_totals_use_the_real_count_after_sampling():
    """A 3000-command path sampled at 500 must not be reported as 500 total."""
    job, base = _job_with_profile()
    commands = [_Command("G1", {"X": float(i)}) for i in range(3000)]
    base.Path = _Path(commands)

    stats = path_contract.get_path_stats(_Document([job]), job_class=_JobProxy)

    assert stats["path"]["truncated"] is True
    assert stats["path"]["total"] == path_contract.MAX_COMMANDS
    assert stats["path"]["total_commands"] == 3000


def test_statistics_use_native_size_not_a_fixture_only_count():
    """Real FreeCAD 1.0.2 Path exposes ``Size``, never ``Count``.

    The old fixture added ``Count`` by hand, so a truncated path reported its
    real total in tests but 0 on every real host. A Path with only ``Size``
    must be summarised correctly.
    """

    class _NativePath:
        """Like a real Path: Size available, no Count attribute at all."""

        def __init__(self, count):
            self.Size = count
            self.Commands = [_Command("G1", {"X": float(i)}) for i in range(count)]

    path = _NativePath(700)

    result = path_contract._command_statistics(path)

    assert result["total_commands"] == 700
    assert result["truncated"] is True
    assert result["total"] == path_contract.MAX_COMMANDS


def test_oversized_path_is_gated_before_its_commands_are_copied(monkeypatch):
    """The native Size is a resource gate; a huge path is never materialised.

    ``Path.Commands`` copies every command, so a million-command toolpath would
    exhaust memory if the sample limit were the only bound. Gate on Size first
    and return an explicitly incomplete summary without touching ``Commands``.
    """
    monkeypatch.setattr(path_contract, "MAX_COMMANDS_MATERIALIZE", 1000)
    huge = _Path([_Command("G1") for _ in range(1000 + 5)])
    job, base = _job_with_profile()
    base.Path = huge

    result = path_contract._command_statistics(huge)
    listed = path_contract.list_path_jobs(_Document([job]), _JobProxy)["jobs"][0]
    stats = path_contract.get_path_stats(_Document([job]), job_class=_JobProxy)

    assert huge.commands_reads == 0  # Commands getter never called
    for summary in (result, listed["operations"][0]["path"], stats["path"]):
        assert summary["total_commands"] == 1005
        assert summary["truncated"] is True
        assert summary["detail_available"] is False
    assert result["total"] == 0
    assert result["sample"] == []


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
def test_real_host_path_uses_size_for_command_counts(tmp_path: Path):
    """A real Path exposes ``Size``; the summary must read it, not ``Count``."""
    import subprocess

    executable = _real_freecad()
    probe = tmp_path / "probe.py"
    probe.write_text(
        "import FreeCAD as App\n"
        "import Path.Main.Job as PathJob\n"
        "import Path.Op.Profile as ProfileOp\n"
        "doc = App.newDocument('SizeProbe')\n"
        "box = doc.addObject('Part::Box', 'Plate')\n"
        "box.Length = 80; box.Width = 50; box.Height = 20\n"
        "doc.recompute()\n"
        "job = doc.addObject('Path::FeaturePython', 'Job')\n"
        "PathJob.ObjectJob(job, [box])\n"
        "doc.recompute()\n"
        "op = doc.addObject('Path::FeaturePython', 'Profile')\n"
        "ProfileOp.ObjectProfile(op, 'Profile')\n"
        "op.Base = (job.Model.Group[0], ['Face6'])\n"
        "op.ToolController = job.Tools.Group[0]\n"
        "job.Operations.addObject(op)\n"
        "doc.recompute()\n"
        "path = op.Path\n"
        "assert hasattr(path, 'Size'), 'native Path must expose Size'\n"
        "assert len(path.Commands) == path.Size\n"
        "doc.saveAs(%r)\n"
        % str(tmp_path / "size_probe.FCStd")
        + "\n"
        + "open(%r, 'w').write(str(path.Size))\n" % str(tmp_path / "size.txt"),
        encoding="utf-8",
    )
    subprocess.run([executable, str(probe)], check=True, capture_output=True, timeout=300)

    expected_size = int((tmp_path / "size.txt").read_text(encoding="utf-8"))
    stats = FreecadBridge(executable, allowed_roots=[tmp_path]).path_stats(
        str(tmp_path / "size_probe.FCStd"), job_name="Job"
    )
    summary = stats["path"]

    # This is the exact regression: reading Count instead of Size reported 0
    # on a real host, so the aggregate must equal the native Size verbatim.
    assert expected_size > 0
    assert summary["total_commands"] == expected_size
    assert summary["total"] == expected_size
    assert summary["detail_available"] is True
    assert summary["truncated"] is False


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
