"""Read-only Path/CAM inspection for the FreeCAD host.

This module runs inside FreeCAD's own interpreter, where the adapter package is
not importable, so ``freecad_driver.py`` loads it by path the way it loads
``presentation.py`` and ``drawing.py``. It therefore imports nothing FreeCAD-
related at module scope: the host calls import inside their functions, which
keeps the pure helpers unit-testable from the wrapper side.

The failure this module exists to prevent is a "CAM job" that is inferred from
object names or labels. FreeCAD stores a Path job as a ``Path::FeaturePython``
whose behaviour lives in a ``PathJob.ObjectJob`` proxy; matching on a name
would report a box labelled "Job" as a CAM job. Job identity is therefore the
proxy type, checked against the actual workbench class, and a host without the
Path workbench reports ``host_limited`` rather than an empty list that looks
like a clean document.

Everything here is a read: the document is opened by the driver, no object is
created, changed or saved, and the source file is never written. Command and
operation listings are bounded so a large job cannot fill a caller's context
with an unbounded toolpath.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

AVAILABLE = "available"
HOST_LIMITED = "host_limited"

# Bounds for the returned payload. A single profile can emit thousands of G-code
# commands; a caller needs a summary and a bounded sample, not the whole file.
MAX_JOBS = 100
MAX_OPERATIONS = 200
MAX_COMMANDS = 500
# Reading ``Path.Commands`` on a real host copies every command into a brand
# new Python list before Python sees it. A million-command path would therefore
# materialise a million wrappers before any of our own bounds run. The native
# ``Path.Size`` is O(1); use it as a gate so an oversized path is never copied.
# Contracts/tests may raise this to force the gate; production stays small.
MAX_COMMANDS_MATERIALIZE = 10000
MAX_COMMAND_PARAMETERS = 8
MAX_LABEL_LENGTH = 256
MAX_POST_ARGS_LENGTH = 512
MAX_CHAIN = 16

# The bridge refuses a result file above 16 MiB, measured as UTF-8 *bytes* on
# disk (``result_path.stat().st_size``). Bound the serialized jobs well below
# that, counting encoded bytes rather than characters: a CJK label is three
# bytes in UTF-8, so a character count could emit ~22 MiB and be rejected
# outright instead of returning a bounded, truncated result. A single job is at
# most a few hundred KiB (bounded operations, each with a bounded command
# sample), so it always fits even when it is the only emitted entry.
MAX_PAYLOAD_BYTES = 12 * 1024 * 1024

# Write-side bounds for CAM job creation and G-code post-processing.
GCODE_SUFFIXES = (".nc", ".gcode", ".ngc", ".tap")
PROFILE_SIDES = ("Outside", "Inside")
PROFILE_DIRECTIONS = ("CW", "CCW")
MAX_MODELS = 100
MAX_FACES = 100
MAX_GCODE_PREVIEW_LINES = 20
MAX_GCODE_PREVIEW_BYTES = 4096
MAX_GCODE_BYTES = 64 * 1024 * 1024
_POST_PROCESSOR_NAME = re.compile(r"^[A-Za-z0-9_]{1,64}$")
_FACE_NAME = re.compile(r"^Face([1-9][0-9]*)$")
_NUMERIC_PROFILE_MAP = (
    ("start_depth", "StartDepth"),
    ("final_depth", "FinalDepth"),
    ("step_down", "StepDown"),
    ("clearance_height", "ClearanceHeight"),
    ("safe_height", "SafeHeight"),
)
_PROFILE_ONLY_PARAMS = (
    "profile_name",
    "face_names",
    "side",
    "direction",
) + tuple(key for key, _prop in _NUMERIC_PROFILE_MAP)

# A Path command is a G-code word plus its parameters. Only the codes that move
# the cutter are counted as rapid/cutting motion; comments and modal lines are
# still counted in ``total`` but do not skew the motion statistics.
_RAPID_CODES = frozenset(("G0", "G00"))
_CUT_CODES = frozenset(("G1", "G01", "G2", "G02", "G3", "G03"))
_AXES = ("x", "y", "z")

# Operations carry many optional editing properties. The subset below is the
# one a machinist reads back to understand a job; it is reported only when the
# host object actually exposes it, so a property that moved between FreeCAD
# releases is omitted rather than guessed.
_OPERATION_PROPERTIES = (
    "Active",
    "Side",
    "Direction",
    "OperationType",
    "CutMode",
    "StartDepth",
    "FinalDepth",
    "StepDown",
    "ClearanceHeight",
    "SafeHeight",
)


class PathCapabilityError(RuntimeError):
    """A Path operation could not be answered truthfully on this host."""

    code = "host_limited"

    def __init__(self, message: str, code: str = "host_limited") -> None:
        super().__init__(message)
        self.code = code


def _number(value: Any) -> Optional[float]:
    """Return a Quantity's value as a plain float, or None if not numeric."""
    raw = getattr(value, "Value", value)
    if isinstance(raw, bool):
        return None
    try:
        number = float(raw)
    except (TypeError, ValueError):
        return None
    # NaN/infinity are not JSON-safe tool results.
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _text(value: Any, limit: int = MAX_LABEL_LENGTH) -> Optional[str]:
    if value is None:
        return None
    text = str(value)
    return text if len(text) <= limit else text[:limit] + "..."


def _class_name(value: Any) -> Optional[str]:
    """The proxy's class name, resolved without importing the workbench."""
    return type(value).__name__ if value is not None else None


def _is_job(obj: Any, job_class: Any) -> bool:
    proxy = getattr(obj, "Proxy", None)
    if proxy is None or job_class is None:
        return False
    try:
        return isinstance(proxy, job_class)
    except TypeError:
        return False


def _group_names(obj: Any, attribute: str) -> List[str]:
    group = getattr(obj, attribute, None)
    members = getattr(group, "Group", None)
    if members is None:
        return []
    return [_text(getattr(item, "Name", item)) for item in members]


def _operation_chain(operation: Any, job_class: Any) -> List[Any]:
    """Follow a Path operation's ``Base`` chain down to its base operation.

    Dress-ups wrap the operation they modify: a dress-up's ``Base`` is the
    operation it changes. The chain follows those links until the object no
    longer carries a ``Path`` (the geometry a base operation cuts), so it ends
    at the base operation that owns the tool controller. A ``Base`` may be a
    ``(object, [sub-elements])`` tuple, and a cycle is impossible in a saved
    document but the visited guard keeps a malformed file from looping.
    """
    chain = [operation]
    visited = {id(operation)}
    current = operation
    for _ in range(MAX_CHAIN):
        base = getattr(current, "Base", None)
        if isinstance(base, (list, tuple)):
            base = base[0] if base else None
        if base is None or _is_job(base, job_class) or not hasattr(base, "Path"):
            break
        if id(base) in visited:
            break
        visited.add(id(base))
        chain.append(base)
        current = base
    return chain


def _tool_number(chain: List[Any]) -> Optional[Any]:
    """Find the tool number along an operation's base chain.

    A dress-up inherits its tool from the operation it wraps, so the lookup
    walks the chain instead of assuming the operation itself owns a
    ``ToolController``. The first controller found is the one that cuts.
    """
    for item in chain:
        controller = getattr(item, "ToolController", None)
        if controller is not None:
            return getattr(controller, "ToolNumber", None)
    return None


def _command_statistics(path: Any) -> Dict[str, Any]:
    """Summarise a Path's toolpath without copying a large command list.

    FreeCAD's ``Path.Commands`` getter builds a fresh Python list of every
    command, so iterating it on a million-command toolpath would materialise a
    million wrappers before any bound here applies. The native ``Path.Size``
    is an O(1) count (``Count`` is accepted for older/test doubles). It is read
    first as a resource gate: an oversized path is reported with its real
    ``total_commands``, ``truncated=True`` and ``detail_available=False`` and
    the command list is never touched.
    """
    result: Dict[str, Any] = {
        "total": 0,
        "total_commands": 0,
        "rapid": 0,
        "cutting": 0,
        "other": 0,
        "axes": {},
        "truncated": False,
        "detail_available": True,
        "sample": [],
    }
    if path is None:
        return result
    size_value = getattr(path, "Size", None)
    if size_value is None:
        size_value = getattr(path, "Count", None)
    size = _number(size_value)
    if size is not None:
        result["total_commands"] = int(size)
    if size is not None and size > MAX_COMMANDS_MATERIALIZE:
        # Gate before reading ``Commands``: the getter copies the whole list.
        result["truncated"] = True
        result["detail_available"] = False
        return result
    commands = getattr(path, "Commands", None)
    if commands is None:
        return result
    limits: Dict[str, List[float]] = {axis: [] for axis in _AXES}
    count = 0
    for command in commands:
        if count >= MAX_COMMANDS:
            result["truncated"] = True
            break
        count += 1
        name = str(getattr(command, "Name", "") or "")
        parameters = getattr(command, "Parameters", None)
        parameters = dict(parameters) if isinstance(parameters, Mapping) else {}
        if name in _RAPID_CODES:
            result["rapid"] += 1
        elif name in _CUT_CODES:
            result["cutting"] += 1
        else:
            result["other"] += 1
        for axis in _AXES:
            gcode_key = axis.upper()
            if gcode_key in parameters:
                value = _number(parameters[gcode_key])
                if value is not None:
                    limits[axis].append(value)
        if len(result["sample"]) < 10:
            # Keep the sample JSON-safe: a G-code parameter is normally a
            # float, but a custom command may carry a FreeCAD Quantity, so
            # fall back to its string form rather than fail the whole call.
            sample_parameters: Dict[str, Any] = {}
            for key in list(parameters)[:MAX_COMMAND_PARAMETERS]:
                value = parameters[key]
                number = _number(value)
                sample_parameters[str(key)] = number if number is not None else _text(value, 64)
            result["sample"].append({"name": _text(name, 64), "parameters": sample_parameters})
    result["total"] = count
    bounds: Dict[str, Dict[str, float]] = {}
    for axis, values in limits.items():
        if values:
            bounds[axis] = {"min": min(values), "max": max(values)}
    result["axes"] = bounds
    # ``total`` is the sampled count; ``total_commands`` is the host's real
    # size. When the host did not expose a size, the sampled count is the only
    # honest number we have. A caller must never read ``total`` as complete
    # once ``truncated`` is set.
    if result["truncated"] and result["total_commands"] == 0:
        result["total_commands"] = count
    return result


def _operation_path(operation: Any, chain: List[Any]) -> Any:
    """Return the Path whose commands the job will actually execute.

    A dress-up such as Dogbone stores its *modified* toolpath on its own
    ``Path``; summarising the base operation's Path would miss the dress-up's
    extra moves and report a toolpath that is never cut. Start with the
    operation in the job's sequence, and walk the base chain only as a fallback
    for a dress-up that does not carry a Path of its own.
    """
    path = getattr(operation, "Path", None)
    if path is not None:
        return path
    for item in chain[1:]:
        path = getattr(item, "Path", None)
        if path is not None:
            return path
    return None


def _operation_payload(operation: Any, job_class: Any) -> Dict[str, Any]:
    chain = _operation_chain(operation, job_class)
    payload: Dict[str, Any] = {
        "name": _text(getattr(operation, "Name", None)),
        "label": _text(getattr(operation, "Label", None)),
        "type_id": _text(getattr(operation, "TypeId", None)),
        "state": [_text(state) for state in (getattr(operation, "State", None) or ())],
        "chain": [_class_name(getattr(item, "Proxy", None)) for item in chain],
        "path": _command_statistics(_operation_path(operation, chain)),
    }
    tool_number = _tool_number(chain)
    if tool_number is not None:
        payload["tool_number"] = tool_number
    base = chain[-1]
    properties: Dict[str, Any] = {}
    for name in _OPERATION_PROPERTIES:
        if hasattr(base, name):
            value = getattr(base, name)
            if isinstance(value, bool):
                properties[name] = value
            elif isinstance(value, (str, int, float)):
                properties[name] = value
            else:
                number = _number(value)
                if number is not None:
                    properties[name] = number
    payload["properties"] = properties
    return payload


def _job_payload(job: Any, job_class: Any) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "name": _text(getattr(job, "Name", None)),
        "label": _text(getattr(job, "Label", None)),
        "type_id": _text(getattr(job, "TypeId", None)),
        "active": bool(getattr(job, "Active", True)),
        "post_processor": _text(getattr(job, "PostProcessor", None)),
        "post_processor_args": _text(getattr(job, "PostProcessorArgs", None), MAX_POST_ARGS_LENGTH),
        "models": _group_names(job, "Model"),
        "tools": _group_names(job, "Tools"),
        "operations": [],
        "truncated": False,
    }
    stock = getattr(job, "Stock", None)
    shape = getattr(stock, "Shape", None)
    box = getattr(shape, "BoundBox", None)
    if box is not None:
        coordinates = (
            _number(getattr(box, "XMin", None)),
            _number(getattr(box, "YMin", None)),
            _number(getattr(box, "ZMin", None)),
            _number(getattr(box, "XMax", None)),
            _number(getattr(box, "YMax", None)),
            _number(getattr(box, "ZMax", None)),
        )
        if all(value is not None for value in coordinates):
            payload["stock_bounds_mm"] = {
                "x": [coordinates[0], coordinates[3]],
                "y": [coordinates[1], coordinates[4]],
                "z": [coordinates[2], coordinates[5]],
            }
    operations = getattr(getattr(job, "Operations", None), "Group", None) or ()
    matched_operations = len(operations)
    count = 0
    for operation in operations:
        if count >= MAX_OPERATIONS:
            payload["truncated"] = True
            break
        payload["operations"].append(_operation_payload(operation, job_class))
        count += 1
    payload["operation_count"] = count
    payload["matched_operation_count"] = matched_operations
    return payload


def _probe_path() -> Dict[str, Any]:
    """Report whether Path inspection can run, without opening a document."""
    result: Dict[str, Any] = {
        "status": HOST_LIMITED,
        "path_workbench": False,
        "min_version": "1.0.0",
        "reason": None,
    }
    try:
        import FreeCAD as App

        result["host_version"] = ".".join(list(App.Version())[:3])
        import Path.Main.Job as PathJob  # noqa: F401  (the import is the capability gate)

        result["path_workbench"] = True
        if getattr(PathJob, "ObjectJob", None) is None:
            result["reason"] = "This FreeCAD build exposes Path but not PathJob.ObjectJob."
        else:
            result["status"] = AVAILABLE
    except Exception as error:
        result["reason"] = "The Path workbench probe failed on this host: %s" % error
    return result


def _resolve_job_class(job_class: Any) -> Any:
    """Return the given proxy class, or load it from the real workbench."""
    if job_class is not None:
        return job_class
    try:
        import Path.Main.Job as PathJob
    except Exception as error:
        raise PathCapabilityError(
            "Path workbench is not available on this host: %s" % error
        ) from None
    resolved = getattr(PathJob, "ObjectJob", None)
    if resolved is None:
        raise PathCapabilityError("PathJob.ObjectJob is not available on this host")
    return resolved


def _job_matches_name(job: Any, job_name: str) -> bool:
    """Match a job by internal name or label, allowing spaces and Unicode.

    Labels are FreeCAD's user-facing identifier; a Chinese or spaced label is
    perfectly valid there, so the match must be an equality check on the raw
    attribute rather than a restricted character class.
    """
    return str(getattr(job, "Name", "")) == job_name or str(getattr(job, "Label", "")) == job_name


def list_path_jobs(
    doc: Any, job_class: Any = None, job_name: Optional[str] = None
) -> Dict[str, Any]:
    """List Path jobs in an already-open document, changing nothing.

    ``job_class`` is the ``PathJob.ObjectJob`` proxy type. It is resolved from
    the real workbench in production; accepting it as an argument keeps the
    object-graph logic unit-testable from ordinary Python without FreeCAD.

    Filtering by ``job_name`` happens *before* any bound is applied: a named
    job is the one the caller asked for, even if it is the 101st job in the
    document. Only after the matching jobs are known do the per-job and
    serialized-byte budgets decide how much can be returned, and every bound
    reached sets ``truncated`` alongside the full ``matched_job_count``.
    """
    job_class = _resolve_job_class(job_class)
    candidates: List[Any] = []
    for obj in doc.Objects:
        if not _is_job(obj, job_class):
            continue
        if job_name is not None and not _job_matches_name(obj, str(job_name)):
            continue
        candidates.append(obj)

    jobs: List[Dict[str, Any]] = []
    emitted_bytes = 0
    truncated = False
    for index, obj in enumerate(candidates):
        if index >= MAX_JOBS:
            truncated = True
            break
        payload = _job_payload(obj, job_class)
        # Count UTF-8 bytes, not characters, to match the bridge's on-disk
        # ``st_size`` check; see the MAX_PAYLOAD_BYTES comment above.
        size = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        # A bound reached anywhere below this job - an operation cap or a
        # toolpath command cap - makes the whole listing incomplete, as the
        # documentation promises and callers of ``truncated`` rely on.
        if payload["truncated"] or any(
            operation["path"]["truncated"] for operation in payload["operations"]
        ):
            truncated = True
        # Always emit the first match, however large, so a filtered call never
        # answers "not found" for a job it did locate.
        if jobs and emitted_bytes + size > MAX_PAYLOAD_BYTES:
            truncated = True
            break
        jobs.append(payload)
        emitted_bytes += size
    return {
        "jobs": jobs,
        "job_count": len(jobs),
        "matched_job_count": len(candidates),
        "truncated": truncated,
        "read_only": True,
    }


def get_path_stats(
    doc: Any, job_name: Optional[str] = None, job_class: Any = None
) -> Dict[str, Any]:
    """Return an aggregate toolpath summary over one job or all jobs."""
    listing = list_path_jobs(doc, job_class, job_name)
    jobs = listing["jobs"]
    if job_name is not None and not jobs:
        return {
            "job_name": str(job_name),
            "jobs": [],
            "job_count": 0,
            "operation_count": 0,
            "operation_types": [],
            "tools": [],
            "path": _command_statistics(None),
            "truncated": listing["truncated"],
            "read_only": True,
        }
    totals: Dict[str, Any] = {
        "total": 0,
        "total_commands": 0,
        "rapid": 0,
        "cutting": 0,
        "other": 0,
        "truncated": False,
        "detail_available": True,
    }
    axes: Dict[str, List[float]] = {axis: [] for axis in _AXES}
    operation_types: Dict[str, int] = {}
    tools: Dict[str, int] = {}
    matched_operations = 0
    emitted_operations = 0
    for job in jobs:
        matched_operations += job.get("matched_operation_count", job["operation_count"])
        emitted_operations += job["operation_count"]
        if job.get("truncated"):
            totals["truncated"] = True
        for operation in job["operations"]:
            key = operation["chain"][-1] or "unknown"
            operation_types[key] = operation_types.get(key, 0) + 1
            tool_number = operation.get("tool_number")
            if tool_number is not None:
                tool_key = "T%s" % tool_number
                tools[tool_key] = tools.get(tool_key, 0) + 1
            path = operation["path"]
            # ``total`` is the sampled count so it always equals
            # rapid+cutting+other; the real size, when the host exposes it, is
            # carried separately so a truncated path is never read as complete.
            totals["total"] += path.get("total", 0)
            for field in ("total_commands", "rapid", "cutting", "other"):
                totals[field] = totals.get(field, 0) + path.get(field, 0)
            if path.get("truncated"):
                totals["truncated"] = True
            if not path.get("detail_available", True):
                totals["detail_available"] = False
            for axis, bounds in path.get("axes", {}).items():
                if axis in axes and isinstance(bounds, dict):
                    for value in bounds.values():
                        if isinstance(value, (int, float)):
                            axes[axis].append(value)
    bounds: Dict[str, Dict[str, float]] = {}
    for axis, values in axes.items():
        if values:
            bounds[axis] = {"min": min(values), "max": max(values)}
    return {
        "jobs": [job["name"] for job in jobs],
        "job_count": len(jobs),
        "operation_count": emitted_operations,
        "matched_operation_count": matched_operations,
        "operation_types": [
            {"type": key, "count": value} for key, value in sorted(operation_types.items())
        ],
        "tools": [{"tool": key, "operations": value} for key, value in sorted(tools.items())],
        "path": {
            "total": totals["total"],
            "total_commands": totals["total_commands"],
            "rapid": totals["rapid"],
            "cutting": totals["cutting"],
            "other": totals["other"],
            "axes": bounds,
            "truncated": totals["truncated"],
            "detail_available": totals["detail_available"],
        },
        "truncated": listing["truncated"] or totals["truncated"],
        "read_only": True,
    }


# ---------------------------------------------------------------------------
# Write-side helpers: CAM job creation and built-in G-code post-processing
# ---------------------------------------------------------------------------


def shape_fingerprint(obj: Any) -> Dict[str, Any]:
    """Capture a shape's volume and bounding box to prove geometry is intact."""
    shape = getattr(obj, "Shape", None)
    if shape is None:
        return {"volume": None, "bound_box": None}
    volume = _number(getattr(shape, "Volume", None))
    box = getattr(shape, "BoundBox", None)
    bounds: Optional[List[float]] = None
    if box is not None:
        coords = [
            _number(getattr(box, "XMin", None)),
            _number(getattr(box, "YMin", None)),
            _number(getattr(box, "ZMin", None)),
            _number(getattr(box, "XMax", None)),
            _number(getattr(box, "YMax", None)),
            _number(getattr(box, "ZMax", None)),
        ]
        if all(item is not None for item in coords):
            bounds = [float(item) for item in coords if item is not None]
    return {"volume": volume, "bound_box": bounds}


def job_model_names(job: Any) -> List[str]:
    """Return source object names linked by a job's ``Model`` resource clones."""
    group = getattr(job, "Model", None)
    members = getattr(group, "Group", None) or ()
    names: List[str] = []
    for item in members:
        linked = getattr(item, "Objects", None)
        if linked:
            for source in linked:
                name = _text(getattr(source, "Name", source))
                if name:
                    names.append(name)
        else:
            name = _text(getattr(item, "Name", item))
            if name:
                names.append(name)
    return names


def _finite_number(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise ValueError("%s must be a finite number" % name)
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError("%s must be a finite number" % name) from None
    if not math.isfinite(number):
        raise ValueError("%s must be a finite number" % name)
    return number


def validate_profile_params(params: Mapping[str, Any]) -> Dict[str, Any]:
    """Validate optional bounded Profile milling parameters."""
    cleaned: Dict[str, Any] = {}
    side = params.get("side")
    if side is not None:
        if side not in PROFILE_SIDES:
            raise ValueError("side must be one of %s" % ", ".join(PROFILE_SIDES))
        cleaned["side"] = str(side)
    direction = params.get("direction")
    if direction is not None:
        if direction not in PROFILE_DIRECTIONS:
            raise ValueError("direction must be one of %s" % ", ".join(PROFILE_DIRECTIONS))
        cleaned["direction"] = str(direction)
    for key, _prop in _NUMERIC_PROFILE_MAP:
        value = params.get(key)
        if value is not None:
            cleaned[key] = _finite_number(value, key)
    if "step_down" in cleaned and cleaned["step_down"] <= 0:
        raise ValueError("step_down must be positive")
    if (
        "start_depth" in cleaned
        and "final_depth" in cleaned
        and cleaned["final_depth"] > cleaned["start_depth"]
    ):
        raise ValueError("final_depth must be less than or equal to start_depth")
    if (
        "clearance_height" in cleaned
        and "safe_height" in cleaned
        and cleaned["clearance_height"] < cleaned["safe_height"]
    ):
        raise ValueError("clearance_height must be greater than or equal to safe_height")
    face_names = params.get("face_names")
    if face_names is not None:
        if not isinstance(face_names, (list, tuple)) or not face_names:
            raise ValueError("face_names must be a non-empty list of face names")
        if len(face_names) > MAX_FACES:
            raise ValueError("face_names exceeds the limit of %d faces" % MAX_FACES)
        validated_faces: List[str] = []
        seen = set()
        for item in face_names:
            text = str(item)
            if _FACE_NAME.match(text) is None:
                raise ValueError("Invalid face name: %r (expected e.g. 'Face1')" % (item,))
            if text in seen:
                raise ValueError("Duplicate face name: %s" % text)
            seen.add(text)
            validated_faces.append(text)
        cleaned["face_names"] = validated_faces
    return cleaned


def _available_post_processors(available_posts: Optional[Sequence[str]] = None) -> List[str]:
    if available_posts is not None:
        return sorted(str(name) for name in available_posts)
    try:
        import Path.Preferences as PathPref

        names = PathPref.allAvailablePostProcessors()
    except Exception as error:
        raise PathCapabilityError(
            "FreeCAD Path post-processor discovery is not available on this host: %s" % error
        ) from None
    return sorted(str(name) for name in (names or ()))


def resolve_post_processor_name(
    job: Any, requested: Optional[str], available: Sequence[str]
) -> str:
    """Resolve and validate a built-in post-processor name."""
    candidate = requested if requested is not None else getattr(job, "PostProcessor", None)
    name = str(candidate).strip() if candidate is not None else ""
    if not name:
        raise ValueError(
            "No post_processor specified and the job has no PostProcessor set; "
            "pass one of the built-in post-processors (%d available)" % len(available)
        )
    if _POST_PROCESSOR_NAME.match(name) is None:
        raise ValueError("Invalid post_processor name: %r" % (name,))
    if name not in available:
        sample = ", ".join(list(available)[:12])
        raise ValueError(
            "Post-processor %r is not available on this host (available sample: %s)"
            % (name, sample or "none")
        )
    return name


def _resolve_post_factory(post_factory: Any) -> Any:
    if post_factory is not None:
        return post_factory
    try:
        from Path.Post.Processor import PostProcessorFactory
    except Exception as error:
        raise PathCapabilityError(
            "FreeCAD Path.Post.Processor is not available on this host: %s" % error
        ) from None
    return PostProcessorFactory


def _extract_gcode_output(raw: Any) -> str:
    """Normalise the return value of FreeCAD's ``PostProcessor.export()``."""
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    parts: List[str] = []
    if isinstance(raw, (list, tuple)):
        for entry in raw:
            if isinstance(entry, (list, tuple)) and len(entry) >= 2:
                chunk = entry[1]
            else:
                chunk = entry
            if chunk:
                chunk_text = str(chunk)
                if chunk_text.strip():
                    parts.append(chunk_text)
    if len(parts) > 1:
        raise ValueError(
            "Post-processor returned %d G-code sections (SplitOutput is not supported "
            "by single-file postprocess_path_job); disable SplitOutput on the job" % len(parts)
        )
    return parts[0] if parts else ""


def summarize_gcode_text(text: str) -> Dict[str, Any]:
    """Return byte count, line count, and a bounded preview of G-code text."""
    encoded = text.encode("utf-8")
    lines = text.splitlines()
    preview: List[str] = []
    preview_bytes = 0
    truncated = False
    for line in lines:
        if len(preview) >= MAX_GCODE_PREVIEW_LINES:
            truncated = True
            break
        line_bytes = len((line + "\n").encode("utf-8"))
        if preview and preview_bytes + line_bytes > MAX_GCODE_PREVIEW_BYTES:
            truncated = True
            break
        if len(line.encode("utf-8")) > MAX_GCODE_PREVIEW_BYTES:
            suffix = "..."[:MAX_GCODE_PREVIEW_BYTES]
            limit = MAX_GCODE_PREVIEW_BYTES - len(suffix)
            head = line.encode("utf-8")[:limit].decode("utf-8", errors="ignore")
            preview.append(head + suffix)
            truncated = True
            break
        preview.append(line)
        preview_bytes += line_bytes
    return {
        "bytes": len(encoded),
        "line_count": len(lines),
        "preview": preview,
        "truncated": truncated,
    }


def _set_op_property(op: Any, prop: str, value: Any) -> None:
    """Clear any ExpressionEngine binding before writing an explicit override."""
    if hasattr(op, "setExpression"):
        try:
            op.setExpression(prop, None)
        except Exception:
            pass
    setattr(op, prop, value)


def _next_free_name(doc: Any, prefix: str) -> str:
    existing = {str(getattr(obj, "Name", "")) for obj in doc.Objects}
    if prefix not in existing:
        return prefix
    index = 1
    while True:
        candidate = "%s%03d" % (prefix, index)
        if candidate not in existing:
            return candidate
        index += 1


def _job_command_count(job: Any, job_class: Any) -> Tuple[int, int]:
    """Return ``(operation_count, total_commands)`` for a Path job."""
    operations = getattr(getattr(job, "Operations", None), "Group", None) or ()
    total = 0
    for operation in operations:
        chain = _operation_chain(operation, job_class)
        path = _operation_path(operation, chain)
        if path is None:
            continue
        size_value = getattr(path, "Size", None)
        if size_value is None:
            size_value = getattr(path, "Count", None)
        size = _number(size_value)
        if size is not None:
            total += int(size)
        else:
            commands = getattr(path, "Commands", None)
            if commands is not None:
                total += len(commands)
    return len(operations), total


def _resolve_single_job(doc: Any, job_name: str, job_class: Any) -> Any:
    target = str(job_name)
    matches = [
        obj for obj in doc.Objects if _is_job(obj, job_class) and _job_matches_name(obj, target)
    ]
    if not matches:
        raise ValueError("Path job not found: %s" % target)
    if len(matches) > 1:
        names = ", ".join(str(getattr(obj, "Name", "?")) for obj in matches)
        raise ValueError(
            "Multiple Path jobs match %r (%s); pass the unique internal name" % (target, names)
        )
    return matches[0]


def _resolve_job_and_profile_classes(
    job_class: Any = None, profile_class: Any = None
) -> Tuple[Any, Any]:
    resolved_job = _resolve_job_class(job_class)
    if profile_class is not None:
        return resolved_job, profile_class
    try:
        import Path.Op.Profile as ProfileOp
    except Exception as error:
        raise PathCapabilityError(
            "FreeCAD Path.Op.Profile is not available on this host: %s" % error
        ) from None
    resolved_profile = getattr(ProfileOp, "ObjectProfile", None)
    if resolved_profile is None:
        raise PathCapabilityError("ProfileOp.ObjectProfile is not available on this host")
    return resolved_job, resolved_profile


def build_path_job(
    doc: Any,
    params: Mapping[str, Any],
    job_class: Any = None,
    profile_class: Any = None,
    available_posts: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Create a Path job (and optional Profile op) in ``doc`` without mutating models.

    Returns the creation plan (requested names, profile settings, and pre-write
    source geometry fingerprints) so the caller can save, reopen, and verify
    everything against the persisted document.
    """
    model_names = params.get("model_names")
    if not isinstance(model_names, (list, tuple)) or not model_names:
        raise ValueError("model_names must be a non-empty list of object names")
    if len(model_names) > MAX_MODELS:
        raise ValueError("model_names exceeds the limit of %d objects" % MAX_MODELS)
    requested_models = [str(name) for name in model_names]
    if len(set(requested_models)) != len(requested_models):
        raise ValueError("model_names must not contain duplicates")

    models: List[Any] = []
    source_before: Dict[str, Dict[str, Any]] = {}
    for name in requested_models:
        obj = doc.getObject(name)
        if obj is None:
            raise ValueError("Model object not found in document: %s" % name)
        shape = getattr(obj, "Shape", None)
        if shape is None or (hasattr(shape, "isNull") and shape.isNull()):
            raise ValueError("Model object has no valid shape: %s" % name)
        models.append(obj)
        source_before[name] = shape_fingerprint(obj)

    create_profile = bool(params.get("create_profile", True))
    if not create_profile:
        ignored = [key for key in _PROFILE_ONLY_PARAMS if params.get(key) is not None]
        if ignored:
            raise ValueError(
                "Profile parameters cannot be set when create_profile=False: %s"
                % ", ".join(ignored)
            )
        profile_params: Dict[str, Any] = {}
    else:
        profile_params = validate_profile_params(params)

    requested_post = params.get("post_processor")
    resolved_post: Optional[str] = None
    if requested_post is not None:
        available = _available_post_processors(available_posts)
        resolved_post = resolve_post_processor_name(None, str(requested_post), available)

    job_class, resolved_profile_class = _resolve_job_and_profile_classes(job_class, profile_class)

    requested_job_name = params.get("job_name")
    if requested_job_name is not None:
        job_name = str(requested_job_name)
        if doc.getObject(job_name) is not None:
            raise ValueError("Object already exists in document: %s" % job_name)
    else:
        job_name = _next_free_name(doc, "Job")

    label = params.get("label")
    job = doc.addObject("Path::FeaturePython", job_name)
    job_class(job, models)
    if label is not None:
        job.Label = str(label)
    if resolved_post is not None:
        job.PostProcessor = resolved_post
    doc.recompute()

    profile_name: Optional[str] = None
    if create_profile:
        requested_profile_name = params.get("profile_name")
        if requested_profile_name is not None:
            profile_name = str(requested_profile_name)
            if doc.getObject(profile_name) is not None:
                raise ValueError("Object already exists in document: %s" % profile_name)
        else:
            profile_name = _next_free_name(doc, "Profile")
        model_group = getattr(getattr(job, "Model", None), "Group", None) or ()
        if not model_group:
            raise RuntimeError("FreeCAD did not populate job.Model.Group after creating the job")
        base_clone = model_group[0]
        face_names = profile_params.get("face_names") or []
        if face_names:
            clone_shape = getattr(base_clone, "Shape", None)
            face_count = len(getattr(clone_shape, "Faces", None) or ())
            for face in face_names:
                match = _FACE_NAME.match(face)
                if match is None or int(match.group(1)) > face_count:
                    raise ValueError(
                        "Face %s does not exist on %s (object has %d face(s))"
                        % (face, requested_models[0], face_count)
                    )
        tools_group = getattr(getattr(job, "Tools", None), "Group", None) or ()
        if not tools_group:
            raise RuntimeError("FreeCAD did not populate job.Tools.Group after creating the job")
        op = doc.addObject("Path::FeaturePython", profile_name)
        resolved_profile_class(op, profile_name, parentJob=job)
        # Leave op.Base empty when no faces are specified: on FreeCAD 1.0/1.1,
        # assigning ``(base_clone, [])`` makes Path.Op.Profile take the
        # selected-geometry branch instead of generating an exterior contour.
        if face_names:
            op.Base = (base_clone, list(face_names))
        op.ToolController = tools_group[0]
        if op not in (getattr(getattr(job, "Operations", None), "Group", None) or ()):
            job.Operations.addObject(op)
        if "side" in profile_params:
            op.Side = profile_params["side"]
        if "direction" in profile_params:
            op.Direction = profile_params["direction"]
        for key, prop in _NUMERIC_PROFILE_MAP:
            if key in profile_params:
                _set_op_property(op, prop, profile_params[key])
        doc.recompute()

    return {
        "job_name": job_name,
        "label": str(label) if label is not None else str(getattr(job, "Label", job_name)),
        "label_requested": label is not None,
        "model_names": requested_models,
        "post_processor": resolved_post,
        "create_profile": create_profile,
        "profile_name": profile_name,
        "profile_params": profile_params,
        "source_before": source_before,
    }


def verify_created_path_job(
    doc: Any, plan: Mapping[str, Any], read_back: Any, job_class: Any = None
) -> Dict[str, Any]:
    """Read back a saved & reopened Path job and assert every contract invariant."""
    resolved_job_class = _resolve_job_class(job_class)
    job_name = str(plan["job_name"])
    job = doc.getObject(job_name)
    read_back.exists("job", job_name, job)
    read_back.check(
        _is_job(job, resolved_job_class),
        "job.proxy",
        "PathJob.ObjectJob",
        _class_name(getattr(job, "Proxy", None)),
        "The saved object is not recognised as a PathJob.ObjectJob after reopening.",
    )
    if plan.get("label_requested"):
        read_back.check(
            str(getattr(job, "Label", "")) == str(plan["label"]),
            "job.label",
            plan["label"],
            getattr(job, "Label", None),
        )
    if plan.get("post_processor") is not None:
        read_back.check(
            str(getattr(job, "PostProcessor", "")) == str(plan["post_processor"]),
            "job.post_processor",
            plan["post_processor"],
            getattr(job, "PostProcessor", None),
        )

    expected_models = list(plan["model_names"])
    actual_models = job_model_names(job)
    read_back.check(
        actual_models == expected_models,
        "job.models",
        expected_models,
        actual_models,
        "The reopened job's linked model objects did not match the requested models.",
    )

    # Confirm source model geometry was untouched.
    for model_name, before in plan["source_before"].items():
        source_obj = doc.getObject(model_name)
        read_back.exists("source.%s" % model_name, model_name, source_obj)
        after = shape_fingerprint(source_obj)
        if before.get("volume") is not None:
            read_back.numbers(
                "source.%s.volume" % model_name,
                before["volume"],
                after.get("volume"),
                "Creating a Path job must not alter source model geometry.",
            )
        if before.get("bound_box") is not None:
            read_back.sequences(
                "source.%s.bound_box" % model_name,
                before["bound_box"],
                after.get("bound_box"),
                "Creating a Path job must not alter source model bounds.",
            )

    profile_name = plan.get("profile_name")
    if plan.get("create_profile") and profile_name:
        operations = getattr(getattr(job, "Operations", None), "Group", None) or ()
        op = next(
            (item for item in operations if getattr(item, "Name", None) == profile_name), None
        )
        read_back.exists("profile", profile_name, op)
        op_state = [str(state) for state in (getattr(op, "State", None) or ())]
        error_states = [
            state for state in op_state if "invalid" in state.lower() or "error" in state.lower()
        ]
        read_back.check(
            not error_states,
            "profile.state",
            "no error states",
            op_state,
            "The Profile operation reported an error state after reopening.",
        )
        chain = _operation_chain(op, resolved_job_class)
        path_stats = _command_statistics(_operation_path(op, chain))
        has_toolpath = (
            path_stats["total_commands"] > 0
            if not path_stats.get("detail_available", True)
            else path_stats["cutting"] > 0
        )
        read_back.check(
            has_toolpath,
            "profile.path",
            "non-empty cutting toolpath",
            {
                "total_commands": path_stats["total_commands"],
                "cutting": path_stats["cutting"],
                "detail_available": path_stats.get("detail_available", True),
            },
            "The Profile operation produced no cutting toolpath commands after reopening.",
        )
        profile_params = plan.get("profile_params") or {}
        if "side" in profile_params:
            read_back.check(
                str(getattr(op, "Side", "")) == profile_params["side"],
                "profile.Side",
                profile_params["side"],
                getattr(op, "Side", None),
            )
        if "direction" in profile_params:
            read_back.check(
                str(getattr(op, "Direction", "")) == profile_params["direction"],
                "profile.Direction",
                profile_params["direction"],
                getattr(op, "Direction", None),
            )
        for key, prop in _NUMERIC_PROFILE_MAP:
            if key in profile_params:
                read_back.numbers(
                    "profile.%s" % prop,
                    profile_params[key],
                    _number(getattr(op, prop, None)),
                    "Profile property %s did not survive save/reopen." % prop,
                )

    stats = get_path_stats(doc, job_name=job_name, job_class=resolved_job_class)
    listing = list_path_jobs(doc, job_class=resolved_job_class, job_name=job_name)
    return {
        "job_name": job_name,
        "profile_name": profile_name,
        "model_names": expected_models,
        "post_processor": _text(getattr(job, "PostProcessor", None)),
        "job": listing["jobs"][0] if listing["jobs"] else None,
        "stats": stats,
    }


def postprocess_path_job(
    doc: Any,
    params: Mapping[str, Any],
    read_back: Any,
    job_class: Any = None,
    post_factory: Any = None,
    available_posts: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Post-process an existing Path job to G-code at ``params['output_path']``.

    A job with zero toolpath commands returns an explicit empty result
    (``exported=False``) without writing any file. Non-empty output is written
    as UTF-8, read back from disk, and checked for byte size and SHA-256.
    """
    resolved_job_class = _resolve_job_class(job_class)
    job_name = str(params["job_name"])
    output_path = str(params["output_path"])
    job = _resolve_single_job(doc, job_name, resolved_job_class)
    available = _available_post_processors(available_posts)
    post_name = resolve_post_processor_name(job, params.get("post_processor"), available)

    operation_count, command_count = _job_command_count(job, resolved_job_class)
    if operation_count == 0 or command_count == 0:
        return {
            "exported": False,
            "job_name": _text(getattr(job, "Name", job_name)),
            "job_label": _text(getattr(job, "Label", job_name)),
            "post_processor": post_name,
            "operation_count": operation_count,
            "command_count": command_count,
            "output_path": None,
            "bytes": 0,
            "line_count": 0,
            "sha256": None,
            "preview": [],
            "truncated": False,
            "reason": "Job has no toolpath commands to post-process.",
            "document_modified": False,
        }

    factory = _resolve_post_factory(post_factory)
    post = factory.get_post_processor(job, post_name)
    # FreeCAD 26.3 returns a CAMError instance instead of raising it when a
    # post-processor script cannot be located.
    if isinstance(post, BaseException):
        raise ValueError("Failed to load post-processor %r: %s" % (post_name, post))
    if post is None:
        raise ValueError("Post-processor factory returned nothing for %r" % (post_name,))

    raw_output = post.export()
    gcode_text = _extract_gcode_output(raw_output)
    if not gcode_text.strip():
        return {
            "exported": False,
            "job_name": _text(getattr(job, "Name", job_name)),
            "job_label": _text(getattr(job, "Label", job_name)),
            "post_processor": post_name,
            "operation_count": operation_count,
            "command_count": command_count,
            "output_path": None,
            "bytes": 0,
            "line_count": 0,
            "sha256": None,
            "preview": [],
            "truncated": False,
            "reason": "Post-processor returned empty G-code output.",
            "document_modified": False,
        }

    encoded = gcode_text.encode("utf-8")
    if len(encoded) > MAX_GCODE_BYTES:
        raise ValueError(
            "Generated G-code exceeds the %d byte limit (%d bytes)"
            % (MAX_GCODE_BYTES, len(encoded))
        )
    expected_sha = hashlib.sha256(encoded).hexdigest()
    # Exclusively create the staged output without following symlinks so a race
    # between the bridge's mkstemp/unlink and this write cannot escape the root.
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
    )
    descriptor = os.open(output_path, flags, 0o666)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(encoded)

    exists = os.path.isfile(output_path)
    read_back.check(
        exists,
        "artifact.exists",
        True,
        exists,
        "The G-code file was not present on disk after writing.",
    )
    with open(output_path, "rb") as stream:
        disk_bytes = stream.read()
    read_back.check(
        len(disk_bytes) == len(encoded) and len(disk_bytes) > 0,
        "artifact.bytes",
        len(encoded),
        len(disk_bytes),
        "The G-code file read back from disk differed in size from the written output.",
    )
    actual_sha = hashlib.sha256(disk_bytes).hexdigest()
    read_back.check(
        actual_sha == expected_sha,
        "artifact.sha256",
        expected_sha,
        actual_sha,
        "The G-code file read back from disk differed in content hash.",
    )
    disk_text = disk_bytes.decode("utf-8")
    summary = summarize_gcode_text(disk_text)
    return {
        "exported": True,
        "job_name": _text(getattr(job, "Name", job_name)),
        "job_label": _text(getattr(job, "Label", job_name)),
        "post_processor": post_name,
        "operation_count": operation_count,
        "command_count": command_count,
        "output_path": output_path,
        "bytes": summary["bytes"],
        "line_count": summary["line_count"],
        "sha256": actual_sha,
        "preview": summary["preview"],
        "truncated": summary["truncated"],
        "document_modified": False,
    }
