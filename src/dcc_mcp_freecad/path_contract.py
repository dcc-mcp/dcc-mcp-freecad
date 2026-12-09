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

from typing import Any, Dict, List, Mapping, Optional

AVAILABLE = "available"
HOST_LIMITED = "host_limited"

# Bounds for the returned payload. A single profile can emit thousands of G-code
# commands; a caller needs a summary and a bounded sample, not the whole file.
MAX_JOBS = 100
MAX_OPERATIONS = 200
MAX_COMMANDS = 500
MAX_COMMAND_PARAMETERS = 8
MAX_LABEL_LENGTH = 256
MAX_POST_ARGS_LENGTH = 512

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

    Dress-ups wrap the operation they modify: a dress-up has no
    ``ToolController`` and its ``Base`` is the operation it changes. The chain
    stops at the first object that *carries* a ``ToolController`` -- that is
    the base operation, and it owns the executable ``Path``. Stopping on the
    base's attributes instead would walk past the base operation and land on
    the geometry it cuts (a Clone with no toolpath at all). A ``Base`` may be
    a ``(object, [sub-elements])`` tuple, and a cycle is impossible in a saved
    document but the visited guard keeps a malformed file from looping.
    """
    chain = [operation]
    visited = {id(operation)}
    current = operation
    for _ in range(MAX_OPERATIONS):
        if hasattr(current, "ToolController"):
            break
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


def _command_statistics(path: Any) -> Dict[str, Any]:
    """Summarise a Path's toolpath without copying the whole command list."""
    result: Dict[str, Any] = {
        "total": 0,
        "rapid": 0,
        "cutting": 0,
        "other": 0,
        "axes": {},
        "truncated": False,
        "sample": [],
    }
    if path is None:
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
    if result["truncated"]:
        # FreeCAD's Path object exposes a full command count even when the
        # iterable is long, so report the real size when it is available. A
        # caller must not read ``total`` as the whole toolpath after truncation.
        actual = getattr(path, "Count", None)
        actual_count = _number(actual)
        if actual_count is not None:
            result["total_commands"] = int(actual_count)
    return result


def _operation_payload(operation: Any, job_class: Any) -> Dict[str, Any]:
    chain = _operation_chain(operation, job_class)
    base = chain[-1]
    payload: Dict[str, Any] = {
        "name": _text(getattr(operation, "Name", None)),
        "label": _text(getattr(operation, "Label", None)),
        "type_id": _text(getattr(operation, "TypeId", None)),
        "state": [_text(state) for state in (getattr(operation, "State", None) or ())],
        "chain": [_class_name(getattr(item, "Proxy", None)) for item in chain],
        "path": _command_statistics(getattr(base, "Path", None)),
    }
    tool_controller = getattr(base, "ToolController", None)
    if tool_controller is not None:
        payload["tool_number"] = getattr(tool_controller, "ToolNumber", None)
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
    count = 0
    for operation in operations:
        if count >= MAX_OPERATIONS:
            payload["truncated"] = True
            break
        payload["operations"].append(_operation_payload(operation, job_class))
        count += 1
    payload["operation_count"] = count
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


def list_path_jobs(doc: Any, job_class: Any = None) -> Dict[str, Any]:
    """List the Path jobs in an already-open document, changing nothing.

    ``job_class`` is the ``PathJob.ObjectJob`` proxy type. It is resolved from
    the real workbench in production; accepting it as an argument keeps the
    object-graph logic unit-testable from ordinary Python without FreeCAD.
    """
    job_class = _resolve_job_class(job_class)
    jobs = []
    truncated = False
    for obj in doc.Objects:
        if not _is_job(obj, job_class):
            continue
        if len(jobs) >= MAX_JOBS:
            truncated = True
            break
        jobs.append(_job_payload(obj, job_class))
    return {
        "jobs": jobs,
        "job_count": len(jobs),
        "truncated": truncated,
        "read_only": True,
    }


def get_path_stats(
    doc: Any, job_name: Optional[str] = None, job_class: Any = None
) -> Dict[str, Any]:
    """Return an aggregate toolpath summary over one job or all jobs."""
    listing = list_path_jobs(doc, job_class)
    jobs = listing["jobs"]
    if job_name is not None:
        name = str(job_name)
        jobs = [job for job in jobs if job["name"] == name or job["label"] == name]
        if not jobs:
            return {
                "job_name": name,
                "jobs": [],
                "job_count": 0,
                "operation_count": 0,
                "operation_types": [],
                "tools": [],
                "path": _command_statistics(None),
                "truncated": False,
                "read_only": True,
            }
    totals: Dict[str, Any] = {
        "total": 0,
        "rapid": 0,
        "cutting": 0,
        "other": 0,
        "truncated": False,
    }
    axes: Dict[str, List[float]] = {axis: [] for axis in _AXES}
    operation_types: Dict[str, int] = {}
    tools: Dict[str, int] = {}
    for job in jobs:
        for operation in job["operations"]:
            key = operation["chain"][-1] or "unknown"
            operation_types[key] = operation_types.get(key, 0) + 1
            tool_number = operation.get("tool_number")
            if tool_number is not None:
                tool_key = "T%s" % tool_number
                tools[tool_key] = tools.get(tool_key, 0) + 1
            path = operation["path"]
            for field in ("total", "rapid", "cutting", "other"):
                totals[field] += path.get(field, 0)
            if path.get("truncated"):
                totals["truncated"] = True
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
        "operation_count": sum(job["operation_count"] for job in jobs),
        "operation_types": [
            {"type": key, "count": value} for key, value in sorted(operation_types.items())
        ],
        "tools": [{"tool": key, "operations": value} for key, value in sorted(tools.items())],
        "path": {
            "total": totals["total"],
            "rapid": totals["rapid"],
            "cutting": totals["cutting"],
            "other": totals["other"],
            "axes": bounds,
            "truncated": totals["truncated"],
        },
        "truncated": listing["truncated"] or totals["truncated"],
        "read_only": True,
    }
