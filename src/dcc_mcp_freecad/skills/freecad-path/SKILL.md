---
name: freecad-path
description: >-
  Read-only skill - inspect FreeCAD Path/CAM jobs and summarise their toolpaths.
  Use when asked to list CAM jobs, operations, tools or G-code statistics in a
  document. Not for creating, editing or posting jobs to machine code.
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
      list jobs inspect read-only manufacturing
    tools: tools.yaml
---

# FreeCAD Path inspection

Two read-only tools expose the manufacturing half of a document without
changing it. `list_path_jobs` lists every Path job with its stock, models,
tools and operation sequence. `get_path_stats` returns an aggregate toolpath
summary: operation types, tool usage, rapid/cutting command counts and axis
bounds.

Both tools are strictly read-only. They open the document in an isolated
FreeCAD child, read the objects, and close it without recomputing or saving.
The source file's hash is checked before and after the call, so an inspection
that somehow wrote the document is reported as a failure rather than a result.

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
