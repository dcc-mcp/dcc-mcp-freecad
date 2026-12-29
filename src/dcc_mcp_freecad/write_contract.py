"""Post-write read-back contract for mutating tools.

The failure mode this module exists to eliminate is **"reported success, model
unchanged"**. In an agent loop that is the most expensive class of bug there is:
the caller receives an affirmative answer, keeps building on it, and the error
only surfaces steps later as an unrelated symptom.

The contract is one sentence:

    A mutating tool returns only after it has read the target back and proven
    that this call's change is actually there.

Anything else is a bug. Specifically, a mutating tool must never:

* return ``None`` because a parameter was not understood;
* return a ``valid: true`` summary computed from inputs instead of state;
* report success when part of the change applied.

Design notes for reusing this in another adapter
------------------------------------------------

Everything here is plain stdlib and knows nothing about FreeCAD, so another
adapter can copy this module unchanged and only supply:

1. ``MUTATING_TOOLS`` / ``READ_ONLY_TOOLS`` — the classification of its own
   method table. A tool that is in neither list fails the classification test,
   so adding a method forces the author to decide whether it owes a read-back.
2. A read-back helper per tool that calls :func:`numbers_match` /
   :func:`sequences_match` and raises :class:`WriteVerificationError`.

Two properties matter more than the exact checks:

* **Expected and actual are always both reported.** A mismatch that only says
  "failed" makes the caller guess; the pair is what makes it actionable.
* **The host version is always attached.** A read-back that disagrees is the
  classic signature of host API drift, and without the version the report is
  unreproducible.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping

try:
    from dcc_mcp_core.runtime.postcondition import (
        POSTCONDITION_SCHEMA_VERSION,
        POSTCONDITION_UNVERIFIED,
        UNVERIFIED_FAIL,
        UNVERIFIED_WARN,
    )
except ImportError:
    # FreeCAD's embedded Python executes this module standalone via
    # importlib.util.spec_from_file_location without dcc-mcp-core installed.
    # Keep exact canonical constants as a safe fallback.
    POSTCONDITION_SCHEMA_VERSION = "dcc-mcp.postcondition.v1"
    POSTCONDITION_UNVERIFIED = "postcondition_unverified"
    UNVERIFIED_FAIL = "fail"
    UNVERIFIED_WARN = "warn"

try:
    from dcc_mcp_core.runtime.postcondition import _json_safe as _core_evidence_value
except ImportError:
    _core_evidence_value = None

_MAX_EVIDENCE_DEPTH = 4
_MAX_EVIDENCE_ITEMS = 16
_MAX_EVIDENCE_STRING_CHARS = 256
_MAX_EVIDENCE_INTEGER_BITS = 512
_TRUNCATED = "<truncated>"
_REDACTED = "<redacted>"
_SENSITIVE_KEY = re.compile(
    r"(?:api[_-]?key|authorization|credential|password|secret|token)",
    re.IGNORECASE,
)


def _bounded_repr(value):
    try:
        text = repr(value)
    except Exception:
        text = "<unrepresentable %s>" % type(value).__name__
    return (
        text
        if len(text) <= _MAX_EVIDENCE_STRING_CHARS
        else text[:_MAX_EVIDENCE_STRING_CHARS] + "..."
    )


def _bounded_key(key):
    try:
        text = key if isinstance(key, str) else str(key)
    except Exception:
        text = "<unrepresentable %s>" % type(key).__name__
    return (
        text
        if len(text) <= _MAX_EVIDENCE_STRING_CHARS
        else text[:_MAX_EVIDENCE_STRING_CHARS] + "..."
    )


def _fallback_evidence_value(value, depth=0):
    """Bound and redact one read-back value, matching core's contract rules."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return (
            value if abs(value).bit_length() <= _MAX_EVIDENCE_INTEGER_BITS else _bounded_repr(value)
        )
    if isinstance(value, float):
        return value if math.isfinite(value) else _bounded_repr(value)
    if isinstance(value, str):
        return (
            value
            if len(value) <= _MAX_EVIDENCE_STRING_CHARS
            else value[:_MAX_EVIDENCE_STRING_CHARS] + "..."
        )
    if depth >= _MAX_EVIDENCE_DEPTH:
        return _bounded_repr(value)
    if isinstance(value, Mapping):
        out = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= _MAX_EVIDENCE_ITEMS:
                out["_truncated"] = True
                break
            key_text = _bounded_key(key)
            out[key_text] = (
                _REDACTED
                if _SENSITIVE_KEY.search(key_text)
                else _fallback_evidence_value(item, depth + 1)
            )
        return out
    if isinstance(value, (list, tuple, set, frozenset)):
        out_list = []
        for index, item in enumerate(value):
            if index >= _MAX_EVIDENCE_ITEMS:
                out_list.append(_TRUNCATED)
                break
            out_list.append(_fallback_evidence_value(item, depth + 1))
        return out_list
    return _bounded_repr(value)


def _evidence_value(value):
    if _core_evidence_value is not None:
        return _core_evidence_value(value)
    return _fallback_evidence_value(value)


SCHEMA_VERSION = 1

# Floating point read-back tolerance. FreeCAD stores lengths in millimetres as
# doubles and round-trips them verbatim, so the tolerance exists to absorb
# unit/serialisation noise, not to excuse a real difference. It is deliberately
# far tighter than any modelling-relevant delta.
DEFAULT_REL_TOLERANCE = 1e-6
DEFAULT_ABS_TOLERANCE = 1e-9

# Tools that change a document or write a file. Every entry owes a read-back.
MUTATING_TOOLS = (
    "document.create",
    "document.save_copy",
    "document.remove_object",
    "model.add_primitive",
    "model.update_primitive",
    "model.transform_object",
    "model.scale_object",
    "model.copy_object",
    "model.mirror_object",
    "model.boolean_operation",
    "model.import_geometry",
    "model.export_geometry",
    "model.fillet_edges",
    "model.chamfer_edges",
    "model.linear_pattern",
    "model.polar_pattern",
    "model.mirror_feature",
    "model.insert_part",
    "sketch.create",
    "sketch.add_geometry",
    "sketch.add_constraint",
    "partdesign.pad",
    "partdesign.pocket",
    "partdesign.revolution",
    "partdesign.groove",
    "partdesign.loft",
    "partdesign.sweep",
    "partdesign.hole",
    # A solve writes a solver input, logs and results. It never writes the
    # caller's document, but it produces artefacts a caller is told to read, so
    # it owes the same proof that they exist and agree with the request.
    "analysis.run_fem",
    "drawing.create_page",
    "drawing.create_copy",
    "drawing.export",
    "path.create_job",
    "path.postprocess_job",
)

# Tools that observe state and change nothing. Kept here so the classification
# test can prove no method is left unclassified.
READ_ONLY_TOOLS = (
    "drawing.inspect_page",
    "system.status",
    "system.fem_probe",
    "analysis.list_faces",
    "document.inspect",
    "document.validate",
    # Path inspection opens the document and reads its objects without
    # recomputing or saving; the bridge proves the source hash is unchanged.
    "path.list_jobs",
    "path.stats",
    "sketch.info",
    # Opens the document, changes view-provider state in memory only, and never
    # saves it, so the caller's document is byte-for-byte untouched. It does
    # write raster files, but the artefact it owes a read-back for is the
    # captured frame, not the document -- and that comparison is a pixel
    # measurement (raster.py), not a WriteVerificationError. It is read-only
    # with respect to the thing this classification guards.
    "document.render_view",
)

# Read-only tools that run in the adapter process instead of the FreeCAD host.
# Listed apart from the two tables above because "does this owe a post-write
# read-back?" only has an answer for the driver's own method table -- and
# because they must keep answering when no FreeCAD host is installed: a caller
# can browse the parts library before it has a document to insert into.
SERVICE_READ_ONLY_TOOLS = ("parts.list",)

TOOL_CLASSIFICATION_ERROR = (
    "every driver method must be listed in write_contract.MUTATING_TOOLS or "
    "write_contract.READ_ONLY_TOOLS; an unclassified method has no answer to "
    "'does this owe a post-write read-back?'"
)


def jsonable(value):
    """Coerce ``value`` into something ``json.dump`` accepts.

    Read-back evidence crosses a process boundary, so anything that cannot be
    represented in JSON is rendered as text rather than dropped: a dropped
    field is how a report ends up saying "expected something, got something".
    """
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        # NaN/Infinity are not valid JSON; keep them visible as text.
        return value if math.isfinite(value) else repr(value)
    if isinstance(value, dict):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [jsonable(item) for item in value]
    return repr(value)


def _describe(value):
    """Render one side of an expected/actual pair compactly."""
    if isinstance(value, (list, tuple)):
        return "[%s]" % ", ".join(_describe(item) for item in value)
    if isinstance(value, dict):
        return "{%s}" % ", ".join("%s: %s" % (key, _describe(item)) for key, item in value.items())
    if isinstance(value, float):
        return repr(value)
    return str(value)


def numbers_match(expected, actual, rel_tolerance=None, abs_tolerance=None):
    """Compare two scalars with the contract's default tolerance."""
    try:
        return math.isclose(
            float(expected),
            float(actual),
            rel_tol=DEFAULT_REL_TOLERANCE if rel_tolerance is None else rel_tolerance,
            abs_tol=DEFAULT_ABS_TOLERANCE if abs_tolerance is None else abs_tolerance,
        )
    except (TypeError, ValueError):
        return False


def sequences_match(expected, actual, rel_tolerance=None, abs_tolerance=None):
    """Compare two numeric sequences element by element.

    A length mismatch is a mismatch, not a truncated comparison: reporting
    three coordinates against two would hide the difference.
    """
    try:
        expected = [float(item) for item in expected]
        actual = [float(item) for item in actual]
    except (TypeError, ValueError):
        return False
    if len(expected) != len(actual):
        return False
    return all(
        numbers_match(item, other, rel_tolerance, abs_tolerance)
        for item, other in zip(expected, actual)
    )


def format_message(payload):
    """Render the human- and agent-readable sentence for a mismatch.

    Deliberately states the tool, the check, both values, and the host version
    in that order: the reader should never have to re-run the call to find out
    what differed.
    """
    tool = payload.get("tool") or "unknown tool"
    check = payload.get("check") or "unknown check"
    message = (
        "%s did not take effect: the post-write read-back disagreed on %s "
        "(expected %s, read back %s)"
        % (
            tool,
            check,
            _describe(payload.get("expected")),
            _describe(payload.get("actual")),
        )
    )
    version = payload.get("host_version")
    if version:
        message += "; host FreeCAD %s" % version
    matrix = payload.get("host_matrix") or {}
    if matrix.get("status"):
        message += " (matrix status: %s)" % matrix["status"]
    remediation = payload.get("remediation")
    if remediation:
        message += ". %s" % remediation
    return message


class WriteVerificationError(RuntimeError):
    """A mutating tool reported success but the read-back disagreed.

    The structured :attr:`payload` travels with the exception so the boundary
    that serialises the error (the driver's ``main``) can forward it verbatim
    and the caller can branch on ``check``/``expected``/``actual`` instead of
    parsing prose.
    """

    def __init__(
        self,
        tool,
        check,
        expected=None,
        actual=None,
        host_version=None,
        host_matrix=None,
        params=None,
        remediation=None,
        message=None,
    ):
        self.payload = {
            "schema_version": SCHEMA_VERSION,
            "tool": tool,
            "check": check,
            "expected": jsonable(expected),
            "actual": jsonable(actual),
            "host_version": host_version,
            "host_matrix": jsonable(host_matrix),
            "params": jsonable(params),
            "remediation": remediation,
        }
        super().__init__(message or format_message(self.payload))

    # Field accessors, so a caller can branch on the structured mismatch
    # without reaching into the payload dictionary.
    @property
    def tool(self):
        return self.payload.get("tool")

    @property
    def check(self):
        return self.payload.get("check")

    @property
    def expected(self):
        return self.payload.get("expected")

    @property
    def actual(self):
        return self.payload.get("actual")

    @property
    def host_version(self):
        return self.payload.get("host_version")

    def to_postcondition(self, adapter_version=None):
        """Return ``dcc-mcp.postcondition.v1`` evidence for this mismatch.

        Always sets ``verified`` to ``False`` and explicitly annotates missing
        host/adapter versions as ``"unavailable"``.
        """
        check_name = self.check or "native_document_readback"
        host_version = self.host_version
        host_label = (
            host_version.strip()
            if isinstance(host_version, str) and host_version.strip()
            else "unavailable"
        )
        adapter_label = (
            adapter_version.strip()
            if isinstance(adapter_version, str) and adapter_version.strip()
            else "unavailable"
        )
        expected = _evidence_value(self.expected)
        actual = _evidence_value(self.actual)
        return {
            "schema_version": POSTCONDITION_SCHEMA_VERSION,
            "verified": False,
            "method": check_name,
            "policy": UNVERIFIED_FAIL,
            "checks": [
                {
                    "method": check_name,
                    "verified": False,
                    "expected": expected,
                    "actual": actual,
                    "error": str(self),
                }
            ],
            "expected": expected,
            "actual": actual,
            "host_version": host_label,
            "adapter_version": adapter_label,
            "tool": self.tool,
        }

    @classmethod
    def from_payload(cls, payload):
        """Rebuild the error on the caller's side of a process boundary."""
        return cls(
            tool=payload.get("tool"),
            check=payload.get("check"),
            expected=payload.get("expected"),
            actual=payload.get("actual"),
            host_version=payload.get("host_version"),
            host_matrix=payload.get("host_matrix"),
            params=payload.get("params"),
            remediation=payload.get("remediation"),
            message=format_message(payload),
        )
