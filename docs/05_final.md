# Step 5 — Format and finalize → `05_final/`

**Purpose:** Turn raw emitted Python into the **deliverable tree**: black-formatted
modules, package `__init__.py` files, compile checks, and the top-level /
per-stage conversion reports.

**Primary code:**
- `emitter/formatting.py` — `format_python_source` (black)
- `Converter._batch_05_final` / `_check_final_compile` (write + compile-check)
- `Converter._run_timed_step` — terminal progress (`01_raw_ast  3.2s`, …)
- `Converter._generate_init_files`
- `Converter._write_report` / `_write_stage_reports`

**Output directory:** `05_final/` plus root `conversion_report.yaml` and
`<stage>/conversion_report.yaml`

## Acronyms for this stage

| Term | Meaning here |
|------|----------------|
| **JSON** | Report format for counts, stage failures, and parse diagnostics. |
| **UTC** | Default run folder timestamps (`output/YYYYMMDDTHHMMSSZ`). |
| **CLI** | `tektonize report` re-prints the same summary `convert` shows at the end. |

## What it does

1. Run **black** on the emitted source (`format_python_source`). The emitted
   source has already been through the compile-and-fix sanitizer (see step 4),
   so most syntax errors are resolved before formatting. On format failure,
   record a soft-ish stage error and fall back to unformatted text so a file
   still lands on disk.
2. Write `05_final/<python-relative-path>`.
3. After all files: generate missing `__init__.py` files under `05_final/` so
   the tree is importable as packages.
4. **Compile-check** every `05_final/**/*.py` with `py_compile`. Failures are
   **hard**: they flip the file (or a synthetic result) to `failed` and appear
   on the `05_final` stage report.
5. Write reports (YAML via `tektonize.report_io`):
   - Top-level `conversion_report.yaml` — totals, `file_results`,
     `stage_summaries`, `stage_timings_seconds`, skipped tests,
     `total_todo_markers` / `total_groovy_comments` counted **only** from
     `05_final/**/*.py` (not from `01_*`…`04_emitted` intermediates), plus
     structured `operation_issues` per file and
     `total_operation_issues` / `operation_issue_summary` (reason codes and
     dispositions: converted / binding_required / unsupported /
     sanitizer_recovery). Marker counts remain for compatibility.
   - Per-stage `*/conversion_report.yaml` — each error is
     `{message, details}` (parse stages fill `details` with span/context from
     `parse_diagnostics`)

## Coverage and source attribution

Converted operations come from the shared lowering analysis, never from comments
such as `# TaskStep(...)`. Credential/image requirements remain `binding_required`.
Legacy TODO/GROOVY/stub comments are tokenized as Python comments so marker-like
strings do not create issues. Actual sanitizer repairs, including warning repairs, are recorded separately with
source owner, labeled fallback spans, original body and root-cause category.

`start_line` / `end_line` refer to original Groovy operation spans when available and
`extras.span_kind` identifies the granularity. A span of zero means unavailable.
Stable `extras.operation_id` values use source signatures and token sequences;
wrapper expansion retains call sites. Generated comment positions live in
`extras.output_line`. Independent `analysis_blocker` records come directly from
analysis, regardless of emitted token-name heuristics. Blocked methods include
`unresolved_dependency`; reporting them does not turn a soft semantic gap into a
hard file failure. Consolidating a blocked body can reduce marker counts without
converting its operations, so TODO reductions are not a coverage percentage.

The root `binding-requirements.json` contains an editable `profile` section and
unresolved `requirements`, and unbound `source_requirements` for traceability. Empty placeholders require real supplied choices.
It is written even when intermediate stage directories are disabled.

`source-manifest.json` fingerprints the captured Groovy input and referenced
available library resources. It records imports, signatures, syntactic call
references, constructor candidates and resource requirements, without claiming
complete dynamic dispatch resolution. It is also written without intermediates.

Per-file `declarative_pipelines` summaries distinguish captured structure from
supported/blocked lifecycle execution and count supported/total isolated bodies.
They include `execution_mode`, independent `execution_blockers` and source
dependency edges. `declarative_lifecycle_converted` refers only to the supported
sequential shared-state subset; it does not assert cluster admission or bindings.
`stage_body_converted` issues refer only to the selected steps body, not its guard,
post actions or enclosing pipeline. Unresolved directives, parameters and bodies
retain source-scoped diagnostics. File emission success retains its existing meaning.
Dependencies can include `factory_contract` records with `status: inspection_only`:
constructor signatures and lazy getter targets remain inspectable even if the
caller is invalid. These records do not make the lifecycle executable or count as
converted operations. Check `model.execution` before building the complete artifact.

## Hard vs soft failures (recap)

| Kind | Stages | Effect on overall `failed` |
|------|--------|----------------------------|
| Soft | `01_raw_ast`, `02_typed_ast` (parse / CST) | Listed in stage reports; file can still `succeed` |
| Hard | `04_emitted`, `05_final` (emit / format / compile) | Increments overall `failed` |

## Stage filters

CLI flags `--stages` and `--no-intermediates` control which directories are written
(`Converter.stage_filter`). `--no-intermediates` keeps only `05_final/`. Reports
are still produced for the run.

## End state

Consumers should treat **`05_final/`** as the conversion product: Python modules
describing incomplete Tekton tasks and pipeline fragments. Follow-up work appears
as structured stubs (env / SecretRef / timeout / git-clone / …), searchable
`TEKTONIZE-TODO` markers for out-of-core gaps, and `# GROOVY:` comments for lines
that could not be converted to Python. The CLI report prints TODO and GROOVY
counts from this tree only (`rg TEKTONIZE-TODO output/<run>/05_final`).
