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
The statistics come from the operation in the job's own sequence: a dress-up
such as Dogbone stores its modified toolpath on its own `Path`, which is the
one that will actually be cut. The tool number is found by walking the base
chain, since a dress-up inherits its tool from the operation it wraps.

A job is recognised by its `PathJob.ObjectJob` proxy, not by its name or label:
a box called `Job` is not a CAM job. A document with no Path jobs returns
`jobs: []`, `job_count: 0`, and `read_only: true` rather than an error.
`get_path_stats` accepts `job_name` with spaces and non-ASCII characters
(FreeCAD labels are user-facing text), and filters the jobs before applying
any bound, so the 101st job is still found by name.

## `get_path_stats`

Aggregates toolpaths across all jobs, or across one job when `job_name` is
given (matched against both the internal name and the label). The result
reports operation types by proxy class, tool usage by tool number, rapid and
cutting command counts, and bounded axis extents.

Both tools truncate output: at most a bounded number of jobs, operations, and
G-code commands are examined, plus a serialized-byte budget that keeps a
listing below the bridge's response limit. The budget counts UTF-8 bytes (as
the bridge measures the result on disk), so non-ASCII labels cannot inflate a
listing past the limit. `matched_job_count` and `matched_operation_count` report
how many items existed before truncation, and `truncated` is set whenever any
limit was reached — including a truncated operation or toolpath nested inside a
job. A caller never receives an unbounded toolpath, and a dropped operation or
command is never mistaken for a complete result.

The true command count comes from the native `Path.Size` (FreeCAD 1.0+ reports
`Size`, not `Count`), so a sampled path still reports its real
`total_commands`. FreeCAD's `Path.Commands` getter copies every command into a
new list, so a huge toolpath is gated *before* that copy: summaries above the
materialisation limit return the real `total_commands` with `truncated: true`
and `detail_available: false`, and never read `Commands` at all. Small paths
keep the bounded command sample and axis extents.

## Host capability

`get_capabilities` reports a `path` block with `status`, `reason`, and
`path_workbench`. A host without the Path workbench reports `host_limited`
with a reason, so an empty job list cannot be confused with an unsupported
host. Calling the tools on such a host returns a structured error rather than
a silently empty result.

See `tools.yaml` in the `freecad-path` skill for the exact input schemas and
bounds.
