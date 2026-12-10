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

import json
from typing import Any, Dict, List, Mapping, Optional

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
    """A Path inspection could not be answered truthfully on this host."""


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
