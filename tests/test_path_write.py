"""Write-side Path/CAM contract: job creation, post-processing, and read-back.

Covers pure parameter validation, read-back mismatch detection, bridge staging
and overwrite protection, empty-toolpath handling, and real-host end-to-end
verification through ``FreecadBridge``.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any, List, Optional

import pytest

from dcc_mcp_freecad import MUTATING_TOOLS, path_contract, write_contract
from dcc_mcp_freecad.bridge import BridgeError, FreecadBridge

# ---------------------------------------------------------------------------
# Minimal FreeCAD Path object-graph doubles
# ---------------------------------------------------------------------------


class _BoundBox:
    def __init__(self, low=(0.0, 0.0, 0.0), high=(80.0, 50.0, 20.0)):
        self.XMin, self.YMin, self.ZMin = (float(v) for v in low)
        self.XMax, self.YMax, self.ZMax = (float(v) for v in high)


class _Shape:
    def __init__(self, volume=80000.0, faces=6, null=False, box=None):
        self.Volume = float(volume)
        self.Faces = [object()] * faces
        self.BoundBox = box if box is not None else _BoundBox()
        self._null = null

    def isNull(self):
        return self._null


class _Command:
    def __init__(self, name, parameters=None):
        self.Name = name
        self.Parameters = parameters or {}


class _Path:
    def __init__(self, commands):
        self.Commands = list(commands)
        self.Size = len(self.Commands)


class _Group:
    def __init__(self, members=()):
        self.Group = list(members)

    def addObject(self, obj):
        self.Group.append(obj)


class _Object:
    def __init__(self, name, type_id="Part::Box", shape=None, proxy=None):
        self.Name = name
        self.Label = name
        self.TypeId = type_id
        self.Shape = shape
        self.Proxy = proxy
        self.State = ["Up-to-date"]
        self.Base = None
        self.cleared_expressions: List[str] = []

    def setExpression(self, prop, expr):
        if expr is None:
            self.cleared_expressions.append(prop)


class _ToolController:
    def __init__(self, number=1):
        self.Name = "TC__5mm_Endmill"
        self.ToolNumber = number


class _ResourceClone:
    def __init__(self, source):
        self.Name = "Clone"
        self.Label = "Model-%s" % source.Name
        self.Objects = [source]
        self.Shape = source.Shape


class _JobProxy:
    def __init__(self, obj, models):
        obj.Proxy = self
        obj.PostProcessor = ""
        obj.PostProcessorArgs = ""
        obj.Model = _Group([_ResourceClone(m) for m in models])
        obj.Tools = _Group([_ToolController(1)])
        obj.Operations = _Group([])
        obj.Stock = _Object("Stock", shape=_Shape())


class _ProfileProxy:
    def __init__(self, obj, name, parentJob=None):
        obj.Proxy = self
        self.parent_job = parentJob
        obj.Label = name
        obj.Side = "Outside"
        obj.Direction = "CW"
        obj.StartDepth = 21.0
        obj.FinalDepth = 0.0
        obj.StepDown = 5.0
        obj.ClearanceHeight = 26.0
        obj.SafeHeight = 24.0
        obj.Path = _Path(
            [
                _Command("(Profile)"),
                _Command("G0", {"Z": 26.0}),
                _Command("G1", {"X": 80.0, "Y": 0.0, "Z": 15.0}),
            ]
        )
        if parentJob is not None:
            parentJob.Operations.addObject(obj)


class _Document:
    def __init__(self, objects=()):
        self.Objects = list(objects)

    def getObject(self, name):
        return next((item for item in self.Objects if item.Name == name), None)

    def addObject(self, type_id, name):
        obj = _Object(name, type_id=type_id)
        self.Objects.append(obj)
        return obj

    def recompute(self):
        pass


class _ReadBackRecorder:
    def __init__(self, tool="path.create_job"):
        self.tool = tool
        self.checks: List[str] = []

    def check(self, condition, name, expected, actual, remediation=None):
        self.checks.append(name)
        if not condition:
            raise write_contract.WriteVerificationError(
                tool=self.tool,
                check=name,
                expected=expected,
                actual=actual,
                host_version="1.1.4",
                remediation=remediation,
            )
        return True

    def exists(self, name, expected_name, obj):
        return self.check(obj is not None, "%s.exists" % name, expected_name, None)

    def numbers(self, name, expected, actual, remediation=None, rel_tolerance=None):
        return self.check(
            write_contract.numbers_match(expected, actual, rel_tolerance),
            name,
            expected,
            actual,
            remediation,
        )

    def sequences(self, name, expected, actual, remediation=None):
        return self.check(
            write_contract.sequences_match(expected, actual),
            name,
            expected,
            actual,
            remediation,
        )


class _FakePost:
    def __init__(self, output):
        self._output = output

    def export(self):
        return self._output


class _FakePostFactory:
    def __init__(self, result):
        self._result = result
        self.calls = []

    def get_post_processor(self, job, post_name):
        self.calls.append((job.Name, post_name))
        return self._result


# ---------------------------------------------------------------------------
# Pure validation and classification tests
# ---------------------------------------------------------------------------


def test_mutating_path_methods_are_classified():
    assert "path.create_job" in MUTATING_TOOLS
    assert "path.postprocess_job" in MUTATING_TOOLS


def test_validate_profile_params_accepts_bounded_values():
    cleaned = path_contract.validate_profile_params(
        {
            "side": "Inside",
            "direction": "CCW",
            "start_depth": 20,
            "final_depth": 10,
            "step_down": 2.5,
            "clearance_height": 30,
            "safe_height": 25,
            "face_names": ["Face1", "Face6"],
        }
    )
    assert cleaned["side"] == "Inside"
    assert cleaned["direction"] == "CCW"
    assert cleaned["start_depth"] == 20.0
    assert cleaned["final_depth"] == 10.0
    assert cleaned["step_down"] == 2.5
    assert cleaned["face_names"] == ["Face1", "Face6"]


@pytest.mark.parametrize(
    "params, match",
    [
        ({"side": "Center"}, "side must be one of"),
        ({"direction": "UP"}, "direction must be one of"),
        ({"step_down": 0}, "step_down must be positive"),
        ({"step_down": -1}, "step_down must be positive"),
        ({"start_depth": 5, "final_depth": 10}, "final_depth must be less than or equal"),
        ({"clearance_height": 10, "safe_height": 20}, "clearance_height must be greater"),
        ({"start_depth": float("nan")}, "must be a finite number"),
        ({"start_depth": True}, "must be a finite number"),
        ({"face_names": []}, "non-empty list"),
        ({"face_names": ["Face0"]}, "Invalid face name"),
        ({"face_names": ["Face1", "Face1"]}, "Duplicate face name"),
        ({"face_names": ["Edge1"]}, "Invalid face name"),
    ],
)
def test_validate_profile_params_rejects_invalid_inputs(params, match):
    with pytest.raises(ValueError, match=match):
        path_contract.validate_profile_params(params)


def test_summarize_gcode_text_bounds_lines_and_bytes(monkeypatch):
    monkeypatch.setattr(path_contract, "MAX_GCODE_PREVIEW_LINES", 3)
    text = "\n".join("G1 X%d Y0" % i for i in range(10))

    summary = path_contract.summarize_gcode_text(text)

    assert summary["bytes"] == len(text.encode("utf-8"))
    assert summary["line_count"] == 10
    assert summary["preview"] == ["G1 X0 Y0", "G1 X1 Y0", "G1 X2 Y0"]
    assert summary["truncated"] is True


def test_summarize_gcode_text_truncates_multibyte_single_line_by_utf8_bytes(monkeypatch):
    monkeypatch.setattr(path_contract, "MAX_GCODE_PREVIEW_BYTES", 16)
    line = "(" + "铣" * 20 + ")"

    summary = path_contract.summarize_gcode_text(line)

    assert summary["truncated"] is True
    assert len(summary["preview"]) == 1
    assert summary["preview"][0].endswith("...")
    assert len(summary["preview"][0].encode("utf-8")) <= 16


def test_resolve_post_processor_name_rules():
    job = _Object("Job")
    job.PostProcessor = "grbl"
    available = ("grbl", "linuxcnc")

    assert path_contract.resolve_post_processor_name(job, None, available) == "grbl"
    assert path_contract.resolve_post_processor_name(job, "linuxcnc", available) == "linuxcnc"

    job.PostProcessor = ""
    with pytest.raises(ValueError, match="No post_processor specified"):
        path_contract.resolve_post_processor_name(job, None, available)
    with pytest.raises(ValueError, match="not available"):
        path_contract.resolve_post_processor_name(job, "unknown_post", available)
    with pytest.raises(ValueError, match="Invalid post_processor"):
        path_contract.resolve_post_processor_name(job, "bad/name", available)


def test_build_and_verify_path_job_clears_expressions_and_preserves_model():
    plate = _Object("Plate", shape=_Shape(volume=80000.0, faces=6))
    doc = _Document([plate])

    plan = path_contract.build_path_job(
        doc,
        {
            "model_names": ["Plate"],
            "job_name": "PanelJob",
            "label": "面板作业",
            "post_processor": "grbl",
            "face_names": ["Face6"],
            "side": "Inside",
            "direction": "CCW",
            "start_depth": 20.0,
            "final_depth": 12.0,
            "step_down": 4.0,
            "clearance_height": 28.0,
            "safe_height": 24.0,
        },
        job_class=_JobProxy,
        profile_class=_ProfileProxy,
        available_posts=("grbl", "linuxcnc"),
    )

    profile = doc.getObject("Profile")
    assert set(profile.cleared_expressions) == {
        "StartDepth",
        "FinalDepth",
        "StepDown",
        "ClearanceHeight",
        "SafeHeight",
    }

    rb = _ReadBackRecorder("path.create_job")
    result = path_contract.verify_created_path_job(doc, plan, rb, job_class=_JobProxy)

    assert result["job_name"] == "PanelJob"
    assert result["profile_name"] == "Profile"
    assert result["post_processor"] == "grbl"
    assert result["stats"]["path"]["cutting"] == 1
    assert "source.Plate.volume" in rb.checks
    assert "source.Plate.bound_box" in rb.checks
    assert "profile.state" in rb.checks
    assert "profile.path" in rb.checks
    assert "profile.FinalDepth" in rb.checks
    assert profile.Base == (doc.getObject("PanelJob").Model.Group[0], ["Face6"])


def test_build_path_job_passes_parent_job_in_multi_job_document():
    plate = _Object("Plate", shape=_Shape(volume=80000.0, faces=6))
    doc = _Document([plate])

    first = path_contract.build_path_job(
        doc,
        {"model_names": ["Plate"], "job_name": "FirstJob"},
        job_class=_JobProxy,
        profile_class=_ProfileProxy,
    )
    second = path_contract.build_path_job(
        doc,
        {"model_names": ["Plate"], "job_name": "SecondJob"},
        job_class=_JobProxy,
        profile_class=_ProfileProxy,
    )

    job1 = doc.getObject(first["job_name"])
    job2 = doc.getObject(second["job_name"])
    assert len(job1.Operations.Group) == 1
    assert len(job2.Operations.Group) == 1
    assert job2.Operations.Group[0].Proxy.parent_job is job2
    assert job1.Operations.Group[0] is not job2.Operations.Group[0]


def test_build_path_job_leaves_base_empty_without_face_names():
    plate = _Object("Plate", shape=_Shape(volume=80000.0, faces=6))
    doc = _Document([plate])

    plan = path_contract.build_path_job(
        doc,
        {"model_names": ["Plate"], "job_name": "ContourJob"},
        job_class=_JobProxy,
        profile_class=_ProfileProxy,
    )

    profile = doc.getObject("Profile")
    assert profile.Base is None
    rb = _ReadBackRecorder("path.create_job")
    result = path_contract.verify_created_path_job(doc, plan, rb, job_class=_JobProxy)
    assert result["stats"]["path"]["cutting"] == 1
    assert "profile.state" in rb.checks
    assert "profile.path" in rb.checks


def test_verify_path_job_rejects_error_state_and_empty_toolpath():
    plate = _Object("Plate", shape=_Shape(volume=80000.0, faces=6))
    doc = _Document([plate])
    plan = path_contract.build_path_job(
        doc,
        {"model_names": ["Plate"], "job_name": "BadStateJob"},
        job_class=_JobProxy,
        profile_class=_ProfileProxy,
    )
    profile = doc.getObject("Profile")
    profile.State = ["Invalid"]

    with pytest.raises(write_contract.WriteVerificationError) as excinfo:
        path_contract.verify_created_path_job(doc, plan, _ReadBackRecorder(), job_class=_JobProxy)
    assert excinfo.value.check == "profile.state"

    profile.State = ["Up-to-date"]
    profile.Path = _Path([_Command("(Profile)")])
    with pytest.raises(write_contract.WriteVerificationError) as excinfo:
        path_contract.verify_created_path_job(doc, plan, _ReadBackRecorder(), job_class=_JobProxy)
    assert excinfo.value.check == "profile.path"


def test_verify_path_job_accepts_large_unmaterialized_toolpath(monkeypatch):
    monkeypatch.setattr(path_contract, "MAX_COMMANDS_MATERIALIZE", 2)
    plate = _Object("Plate", shape=_Shape(volume=80000.0, faces=6))
    doc = _Document([plate])
    plan = path_contract.build_path_job(
        doc,
        {"model_names": ["Plate"], "job_name": "LargeJob"},
        job_class=_JobProxy,
        profile_class=_ProfileProxy,
    )
    rb = _ReadBackRecorder("path.create_job")
    path_contract.verify_created_path_job(doc, plan, rb, job_class=_JobProxy)
    assert "profile.path" in rb.checks


@pytest.mark.parametrize(
    "extra",
    [
        {"profile_name": "MyProfile"},
        {"face_names": ["Face1"]},
        {"side": "Inside"},
        {"direction": "CCW"},
        {"start_depth": 10.0},
        {"final_depth": 0.0},
        {"step_down": 2.0},
        {"clearance_height": 20.0},
        {"safe_height": 15.0},
    ],
)
def test_build_path_job_rejects_profile_params_when_create_profile_false(extra):
    plate = _Object("Plate", shape=_Shape(volume=80000.0, faces=6))
    doc = _Document([plate])
    params = {"model_names": ["Plate"], "create_profile": False}
    params.update(extra)

    with pytest.raises(ValueError, match="create_profile=False"):
        path_contract.build_path_job(doc, params, job_class=_JobProxy, profile_class=_ProfileProxy)


def test_verify_path_job_detects_mutated_source_geometry():
    plate = _Object("Plate", shape=_Shape(volume=80000.0, faces=6))
    doc = _Document([plate])
    plan = path_contract.build_path_job(
        doc,
        {"model_names": ["Plate"], "create_profile": False},
        job_class=_JobProxy,
        profile_class=_ProfileProxy,
    )
    plate.Shape = _Shape(volume=79000.0, faces=6)

    with pytest.raises(write_contract.WriteVerificationError) as excinfo:
        path_contract.verify_created_path_job(doc, plan, _ReadBackRecorder(), job_class=_JobProxy)

    assert excinfo.value.check == "source.Plate.volume"


def test_build_path_job_rejects_missing_model_face_and_existing_name():
    plate = _Object("Plate", shape=_Shape(volume=100.0, faces=6))
    doc = _Document([plate])

    with pytest.raises(ValueError, match="not found"):
        path_contract.build_path_job(
            doc, {"model_names": ["Missing"]}, job_class=_JobProxy, profile_class=_ProfileProxy
        )
    with pytest.raises(ValueError, match="already exists"):
        path_contract.build_path_job(
            doc,
            {"model_names": ["Plate"], "job_name": "Plate"},
            job_class=_JobProxy,
            profile_class=_ProfileProxy,
        )
    with pytest.raises(ValueError, match="Face99 does not exist"):
        path_contract.build_path_job(
            doc,
            {"model_names": ["Plate"], "face_names": ["Face99"]},
            job_class=_JobProxy,
            profile_class=_ProfileProxy,
        )


def test_postprocess_exports_and_reads_back_file(tmp_path: Path):
    plate = _Object("Plate", shape=_Shape())
    doc = _Document([plate])
    path_contract.build_path_job(
        doc,
        {"model_names": ["Plate"], "job_name": "Job", "post_processor": "grbl"},
        job_class=_JobProxy,
        profile_class=_ProfileProxy,
        available_posts=("grbl",),
    )
    gcode = "(test)\nG21\nG0 Z26\nG1 X80 Y0 Z15\nM2\n"
    out = tmp_path / "out.nc"
    rb = _ReadBackRecorder("path.postprocess_job")
    factory = _FakePostFactory(_FakePost([("allitems", gcode)]))

    result = path_contract.postprocess_path_job(
        doc,
        {"job_name": "Job", "output_path": str(out)},
        rb,
        job_class=_JobProxy,
        post_factory=factory,
        available_posts=("grbl",),
    )

    assert result["exported"] is True
    assert result["document_modified"] is False
    assert "read_only" not in result
    assert result["post_processor"] == "grbl"
    assert result["bytes"] == len(gcode.encode("utf-8"))
    assert result["line_count"] == 5
    assert result["sha256"] == hashlib.sha256(gcode.encode("utf-8")).hexdigest()
    assert out.read_text(encoding="utf-8") == gcode
    assert factory.calls == [("Job", "grbl")]
    assert "artifact.sha256" in rb.checks


def test_postprocess_rejects_split_output_multiple_sections(tmp_path: Path):
    plate = _Object("Plate", shape=_Shape())
    doc = _Document([plate])
    path_contract.build_path_job(
        doc,
        {"model_names": ["Plate"], "job_name": "Job", "post_processor": "grbl"},
        job_class=_JobProxy,
        profile_class=_ProfileProxy,
        available_posts=("grbl",),
    )
    out = tmp_path / "split.nc"
    factory = _FakePostFactory(_FakePost([("op1", "G1 X1\nM2\n"), ("op2", "G1 X2\nM2\n")]))

    with pytest.raises(ValueError, match="SplitOutput"):
        path_contract.postprocess_path_job(
            doc,
            {"job_name": "Job", "output_path": str(out)},
            _ReadBackRecorder("path.postprocess_job"),
            job_class=_JobProxy,
            post_factory=factory,
            available_posts=("grbl",),
        )
    assert not out.exists()


def test_postprocess_refuses_existing_staged_target(tmp_path: Path):
    plate = _Object("Plate", shape=_Shape())
    doc = _Document([plate])
    path_contract.build_path_job(
        doc,
        {"model_names": ["Plate"], "job_name": "Job", "post_processor": "grbl"},
        job_class=_JobProxy,
        profile_class=_ProfileProxy,
        available_posts=("grbl",),
    )
    out = tmp_path / "preexisting.nc"
    out.write_text("do not overwrite", encoding="utf-8")
    factory = _FakePostFactory(_FakePost([("allitems", "G21\nG1 X1\nM2\n")]))

    with pytest.raises(FileExistsError):
        path_contract.postprocess_path_job(
            doc,
            {"job_name": "Job", "output_path": str(out)},
            _ReadBackRecorder("path.postprocess_job"),
            job_class=_JobProxy,
            post_factory=factory,
            available_posts=("grbl",),
        )
    assert out.read_text(encoding="utf-8") == "do not overwrite"


def test_postprocess_empty_job_returns_empty_result_without_writing_file(tmp_path: Path):
    plate = _Object("Plate", shape=_Shape())
    doc = _Document([plate])
    path_contract.build_path_job(
        doc,
        {
            "model_names": ["Plate"],
            "job_name": "EmptyJob",
            "post_processor": "grbl",
            "create_profile": False,
        },
        job_class=_JobProxy,
        profile_class=_ProfileProxy,
        available_posts=("grbl",),
    )
    out = tmp_path / "should_not_exist.nc"
    factory = _FakePostFactory(_FakePost([("allitems", "G21\nM2\n")]))

    result = path_contract.postprocess_path_job(
        doc,
        {"job_name": "EmptyJob", "output_path": str(out)},
        _ReadBackRecorder("path.postprocess_job"),
        job_class=_JobProxy,
        post_factory=factory,
        available_posts=("grbl",),
    )

    assert result["exported"] is False
    assert result["document_modified"] is False
    assert "read_only" not in result
    assert result["output_path"] is None
    assert result["bytes"] == 0
    assert result["command_count"] == 0
    assert result["sha256"] is None
    assert not out.exists()
    assert factory.calls == []


def test_postprocess_handles_returned_cam_error_and_host_limited():
    plate = _Object("Plate", shape=_Shape())
    doc = _Document([plate])
    path_contract.build_path_job(
        doc,
        {"model_names": ["Plate"], "job_name": "Job", "post_processor": "grbl"},
        job_class=_JobProxy,
        profile_class=_ProfileProxy,
        available_posts=("grbl",),
    )
    # FreeCAD 26.3 returns CAMError instead of raising it.
    factory = _FakePostFactory(RuntimeError("script missing"))

    with pytest.raises(ValueError, match="Failed to load post-processor"):
        path_contract.postprocess_path_job(
            doc,
            {"job_name": "Job", "output_path": "unused.nc"},
            _ReadBackRecorder("path.postprocess_job"),
            job_class=_JobProxy,
            post_factory=factory,
            available_posts=("grbl",),
        )

    err = path_contract.PathCapabilityError("Path workbench unavailable")
    assert err.code == "host_limited"


# ---------------------------------------------------------------------------
# Bridge contract tests
# ---------------------------------------------------------------------------


class _RecordingWriteBridge(FreecadBridge):
    def __init__(self, root: Path, export_payload: Optional[dict[str, Any]] = None):
        super().__init__(allowed_roots=[root])
        self.executable = "fake-freecadcmd"
        self.calls = []
        self._export_payload = export_payload

    def _invoke(self, method, params, timeout_secs=120):
        self.calls.append((method, dict(params)))
        if method == "path.create_job":
            return {"job_name": params.get("job_name", "Job"), "verified": ["job.exists"]}
        if method == "document.inspect":
            return {"object_count": 2, "objects": []}
        if method == "path.postprocess_job":
            if self._export_payload is not None:
                return dict(self._export_payload)
            content = b"(ok)\nG21\nG1 X10\nM2\n"
            Path(params["output_path"]).write_bytes(content)
            return {
                "exported": True,
                "job_name": params["job_name"],
                "post_processor": "grbl",
                "bytes": len(content),
                "line_count": 4,
                "sha256": hashlib.sha256(content).hexdigest(),
                "preview": ["(ok)", "G21", "G1 X10", "M2"],
                "truncated": False,
                "verified": ["artifact.exists", "artifact.bytes", "artifact.sha256"],
            }
        raise AssertionError("Unexpected method: %s" % method)


def _doc_file(tmp_path: Path, name: str = "panel.FCStd") -> Path:
    doc = tmp_path / name
    doc.write_bytes(b"known-good-fcstd")
    return doc


def test_bridge_postprocess_stages_verifies_and_enforces_overwrite(tmp_path: Path):
    bridge = _RecordingWriteBridge(tmp_path)
    doc = _doc_file(tmp_path)
    out = tmp_path / "panel.nc"

    result = bridge.postprocess_path_job(str(doc), "Job", str(out))

    assert result["exported"] is True
    assert result["output_path"] == str(out)
    assert result["overwritten"] is False
    assert out.is_file()
    assert doc.read_bytes() == b"known-good-fcstd"

    with pytest.raises(BridgeError, match="overwrite=true"):
        bridge.postprocess_path_job(str(doc), "Job", str(out))

    replaced = bridge.postprocess_path_job(str(doc), "Job", str(out), overwrite=True)
    assert replaced["overwritten"] is True


def test_bridge_postprocess_rejects_bad_suffix_and_outside_roots(tmp_path: Path):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    doc = _doc_file(allowed)
    bridge = _RecordingWriteBridge(allowed)

    with pytest.raises(BridgeError, match="Unsupported output extension"):
        bridge.postprocess_path_job(str(doc), "Job", str(allowed / "out.txt"))
    with pytest.raises(BridgeError, match="outside DCC_MCP_FREECAD_ALLOWED_ROOTS"):
        bridge.postprocess_path_job(str(doc), "Job", str(tmp_path / "outside.nc"))
    assert bridge.calls == []


def test_bridge_postprocess_empty_result_does_not_create_output(tmp_path: Path):
    bridge = _RecordingWriteBridge(
        tmp_path,
        export_payload={
            "exported": False,
            "job_name": "Job",
            "command_count": 0,
            "reason": "empty",
        },
    )
    doc = _doc_file(tmp_path)
    out = tmp_path / "empty.nc"

    result = bridge.postprocess_path_job(str(doc), "Job", str(out))

    assert result["exported"] is False
    assert result["output_path"] is None
    assert result["bytes"] == 0
    assert not out.exists()


def test_bridge_postprocess_detects_mismatched_artifact_hash(tmp_path: Path):
    bridge = _RecordingWriteBridge(tmp_path)
    doc = _doc_file(tmp_path)
    out = tmp_path / "tampered.nc"

    def bad_invoke(method, params, timeout_secs=120):
        Path(params["output_path"]).write_bytes(b"real-bytes")
        return {
            "exported": True,
            "bytes": len(b"real-bytes"),
            "sha256": "0" * 64,
        }

    bridge._invoke = bad_invoke  # type: ignore[method-assign]

    with pytest.raises(write_contract.WriteVerificationError):
        bridge.postprocess_path_job(str(doc), "Job", str(out))
    assert not out.exists()


def test_bridge_postprocess_detects_document_mutation(tmp_path: Path):
    bridge = _RecordingWriteBridge(tmp_path)
    doc = _doc_file(tmp_path)
    out = tmp_path / "mutated.nc"

    def mutating_invoke(method, params, timeout_secs=120):
        doc.write_bytes(b"changed")
        return {"exported": False, "command_count": 0}

    bridge._invoke = mutating_invoke  # type: ignore[method-assign]

    with pytest.raises(BridgeError, match="must not write the document"):
        bridge.postprocess_path_job(str(doc), "Job", str(out))


def test_bridge_create_path_job_rejects_bool_numbers_and_bare_strings(tmp_path: Path):
    bridge = _RecordingWriteBridge(tmp_path)
    doc = _doc_file(tmp_path)

    with pytest.raises(BridgeError, match="model_names must be a sequence"):
        bridge.create_path_job(str(doc), model_names="Plate")  # type: ignore[arg-type]
    with pytest.raises(BridgeError, match="face_names must be a sequence"):
        bridge.create_path_job(str(doc), model_names=["Plate"], face_names="Face1")  # type: ignore[arg-type]
    with pytest.raises(BridgeError, match="start_depth must be a finite number"):
        bridge.create_path_job(str(doc), model_names=["Plate"], start_depth=True)
    with pytest.raises(BridgeError, match="final_depth must be a finite number"):
        bridge.create_path_job(str(doc), model_names=["Plate"], final_depth=float("nan"))
    assert bridge.calls == []


def test_bridge_postprocess_ignores_backup_cleanup_oserror(tmp_path: Path, monkeypatch):
    import dcc_mcp_freecad.bridge as bridge_mod

    def fail_cleanup(_staged):
        raise OSError("permission denied")

    monkeypatch.setattr(bridge_mod, "_remove_staged_backups", fail_cleanup)
    bridge = _RecordingWriteBridge(tmp_path)
    doc = _doc_file(tmp_path)
    out = tmp_path / "cleanup.nc"

    result = bridge.postprocess_path_job(str(doc), "Job", str(out))

    assert result["exported"] is True
    assert out.is_file()


def test_bridge_create_path_job_forwards_parameters_and_stages(tmp_path: Path):
    bridge = _RecordingWriteBridge(tmp_path)
    doc = _doc_file(tmp_path)

    result = bridge.create_path_job(
        str(doc),
        model_names=["Plate"],
        job_name="PanelJob",
        post_processor="grbl",
        side="Outside",
        direction="CW",
        start_depth=20.0,
        final_depth=10.0,
        step_down=5.0,
    )

    assert result["job_name"] == "PanelJob"
    assert bridge.calls[0][0] == "path.create_job"
    sent = bridge.calls[0][1]
    assert sent["model_names"] == ["Plate"]
    assert sent["post_processor"] == "grbl"
    assert sent["step_down"] == 5.0
    assert sent["document_path"] != str(doc)  # staged copy


# ---------------------------------------------------------------------------
# Real-host tests (run on CI's pinned FreeCAD 1.0.2 / 1.1.4 lanes)
# ---------------------------------------------------------------------------


def _real_freecad() -> str:
    return os.environ.get("FREECAD_TEST_EXECUTABLE", "")


def _make_plate_doc(executable: str, path: Path) -> None:
    import subprocess

    setup = path.with_suffix(".setup.py")
    setup.write_text(
        "import FreeCAD as App\n"
        "doc = App.newDocument('PlateFixture')\n"
        "box = doc.addObject('Part::Box', 'Plate')\n"
        "box.Length = 80; box.Width = 50; box.Height = 20\n"
        "doc.recompute()\n"
        "doc.saveAs(%r)\n" % str(path),
        encoding="utf-8",
    )
    subprocess.run([executable, str(setup)], check=True, capture_output=True, timeout=300)


@pytest.mark.freecad
@pytest.mark.skipif(not _real_freecad(), reason="FREECAD_TEST_EXECUTABLE is not set")
def test_real_host_creates_path_job_postprocesses_and_preserves_geometry(tmp_path: Path):
    executable = _real_freecad()
    doc = tmp_path / "plate.FCStd"
    _make_plate_doc(executable, doc)
    bridge = FreecadBridge(executable, allowed_roots=[tmp_path])

    created = bridge.create_path_job(
        str(doc),
        model_names=["Plate"],
        job_name="PanelJob",
        post_processor="grbl",
        side="Outside",
        start_depth=20.0,
        final_depth=10.0,
        step_down=5.0,
    )
    assert created["job_name"] == "PanelJob"
    assert "source.Plate.volume" in created["verified"]
    assert "profile.state" in created["verified"]
    assert "profile.path" in created["verified"]
    assert "profile.FinalDepth" in created["verified"]
    assert created["stats"]["path"]["cutting"] > 0

    listed = bridge.list_path_jobs(str(doc))
    assert listed["job_count"] == 1
    assert listed["jobs"][0]["name"] == "PanelJob"

    before_post = doc.read_bytes()
    out = tmp_path / "panel.nc"
    exported = bridge.postprocess_path_job(str(doc), "PanelJob", str(out))
    assert exported["exported"] is True
    assert exported["bytes"] > 0
    assert exported["line_count"] > 0
    assert out.is_file()
    assert doc.read_bytes() == before_post

    with pytest.raises(BridgeError, match="overwrite=true"):
        bridge.postprocess_path_job(str(doc), "PanelJob", str(out))

    replaced = bridge.postprocess_path_job(str(doc), "PanelJob", str(out), overwrite=True)
    assert replaced["overwritten"] is True


@pytest.mark.freecad
@pytest.mark.skipif(not _real_freecad(), reason="FREECAD_TEST_EXECUTABLE is not set")
def test_real_host_postprocess_empty_job_returns_empty_result(tmp_path: Path):
    executable = _real_freecad()
    doc = tmp_path / "empty_cam.FCStd"
    _make_plate_doc(executable, doc)
    bridge = FreecadBridge(executable, allowed_roots=[tmp_path])

    bridge.create_path_job(
        str(doc),
        model_names=["Plate"],
        job_name="EmptyJob",
        post_processor="grbl",
        create_profile=False,
    )
    out = tmp_path / "empty.nc"
    result = bridge.postprocess_path_job(str(doc), "EmptyJob", str(out))

    assert result["exported"] is False
    assert result["document_modified"] is False
    assert "read_only" not in result
    assert result["command_count"] == 0
    assert result["output_path"] is None
    assert not out.exists()


@pytest.mark.freecad
@pytest.mark.skipif(not _real_freecad(), reason="FREECAD_TEST_EXECUTABLE is not set")
def test_real_host_postprocess_rejects_unknown_post_processor(tmp_path: Path):
    executable = _real_freecad()
    doc = tmp_path / "bad_post.FCStd"
    _make_plate_doc(executable, doc)
    bridge = FreecadBridge(executable, allowed_roots=[tmp_path])

    bridge.create_path_job(str(doc), model_names=["Plate"], job_name="Job", post_processor="grbl")
    with pytest.raises(BridgeError, match="not available"):
        bridge.postprocess_path_job(
            str(doc), "Job", str(tmp_path / "bad.nc"), post_processor="nonexistent_post_xyz"
        )
