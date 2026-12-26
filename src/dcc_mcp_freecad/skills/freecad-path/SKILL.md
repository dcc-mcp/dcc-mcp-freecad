---
name: freecad-path
description: >-
  Inspect and create FreeCAD Path/CAM jobs, summarise toolpaths, and export
  G-code via built-in post-processors. Use when asked to list CAM jobs,
  operations, tools, or G-code statistics, create a contour milling job without
  modifying source geometry, or post-process an existing job to a G-code file.
license: MIT
compatibility: "Python 3.7+; FreeCAD 1.0.x or 1.1.x (see compat_matrix.json); dcc-mcp-core 0.22.2+"
allowed-tools: "python"
metadata:
  dcc-mcp:
    dcc: freecad
    layer: domain
    version: "0.11.1"  # x-release-please-version
    tags: [freecad, cam, path, toolpath, gcode, inspection]
    depends: [freecad-session]
    search-hint: >-
      FreeCAD Path CAM job toolpath operation G-code profile milling stats
      list jobs inspect create postprocess export manufacturing
    tools: tools.yaml
---

# FreeCAD Path inspection and CAM authoring

Four tools expose the manufacturing half of a document:

- `list_path_jobs` and `get_path_stats` are strictly read-only. They open the
  document in an isolated FreeCAD child, read the objects, and close it without
  recomputing or saving. The source file's hash is checked before and after the
  call, so an inspection that somehow wrote the document is reported as a
  failure rather than a result.
- `create_path_job` adds a Path/CAM job (and optionally a contour `Profile`
  milling operation with bounded safe parameters) referencing existing document
  objects without modifying their geometry. The staged document is saved,
  reopened, and read back to confirm the job, linked models, source geometry,
  and toolpath before replacing the target file.
- `postprocess_path_job` exports G-code for an existing job using only a
  built-in FreeCAD post-processor. It leaves the source `.FCStd` document
  byte-for-byte unchanged, stages and reads back the exported file, reports
  byte count, line count, SHA-256 and a bounded preview, and requires explicit
  `overwrite: true` before replacing an existing output file. A job with no
  toolpath commands returns an explicit empty result (`exported: false`) rather
  than writing a placeholder G-code file.

A Path job is recognised by its `PathJob.ObjectJob` proxy, not by its name or
label: a box called "Job" is not a CAM job. A document with no Path jobs
returns an empty `jobs` list and a zero count rather than an error. A host with
no Path workbench reports `host_limited` in `get_capabilities` with a reason,
and a call made on such a host returns a structured error rather than an empty
list that looks like a clean document.

Output is bounded. Command statistics sample at most a few G-code lines and
report a `truncated` flag when a job is larger than the bound, so a large
toolpath cannot flood an agent's context. The true command count uses the
native `Path.Size`; paths too large to materialise are reported as truncated
with `detail_available: false` without ever copying their full command list.
