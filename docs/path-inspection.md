# Path/CAM inspection

The `freecad-path` skill exposes two read-only tools for the manufacturing half
of a document. They open an `.FCStd` in the adapter's isolated FreeCAD child,
read the Path objects, and close it again without recomputing or saving.
The bridge hashes the source file before and after the call, so an inspection
that changed the document is reported as a failure instead of a result.

## `list_path_jobs`

Lists every Path job in the document with its stock bounds, source models,
tool controllers, and operation sequence. Each operation carries its proxy
chain, state, tool number, selected editable properties, and a bounded summary
of its toolpath (command counts, axis extents, and a short G-code sample).

A job is recognised by its `PathJob.ObjectJob` proxy, not by its name or label:
a box called `Job` is not a CAM job. A document with no Path jobs returns
`jobs: []`, `job_count: 0`, and `read_only: true` rather than an error.

## `get_path_stats`

Aggregates toolpaths across all jobs, or across one job when `job_name` is
given (matched against both the internal name and the label). The result
reports operation types by proxy class, tool usage by tool number, rapid and
cutting command counts, and bounded axis extents.

Both tools truncate output: at most a bounded number of jobs, operations, and
G-code commands are examined, and a `truncated` flag is set whenever a limit
was reached. A caller never receives an unbounded toolpath.

## Host capability

`get_capabilities` reports a `path` block with `status`, `reason`, and
`path_workbench`. A host without the Path workbench reports `host_limited`
with a reason, so an empty job list cannot be confused with an unsupported
host. Calling the tools on such a host returns a structured error rather than
a silently empty result.

See `tools.yaml` in the `freecad-path` skill for the exact input schemas and
bounds.
