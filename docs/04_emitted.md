# Step 4 — Emit Python source → `04_emitted/`

**Purpose:** Produce **raw Python modules** from the typed AST by running the
class/import/method/expression/Jenkins DSL transformers and concatenating a
complete source file string.

**Primary code:**
- `emitter/python_emitter.py` — `PythonEmitter.emit_file`
- Uses transformers from step 3
- Target types — `tektonize.tekton` (`TaskDefinition`, `TaskStep`,
  `PipelineFragment`, `ParamSchema`) imported into generated code where needed

**Output directory:** `04_emitted/` (`.py` files mirroring the library layout,
with Groovy filenames converted via `groovy_filename_to_python`)

## Acronyms for this stage

| Term | Meaning here |
|------|----------------|
| **AST** | Input: typed AST from step 2. |
| **DSL** | Jenkins calls rewritten or marked TODO during emission. |
| **Tekton** | Generated code *describes* incomplete Task / fragment models; it does not apply YAML to a cluster. |

## What it does

1. Build a module docstring pointing at the original Groovy path.
2. Emit `from __future__ import annotations`.
3. Transform imports (`ImportTransformer`) and collect extra imports required by
   enums, ABCs, dataclasses, Tekton models, etc.
4. Transform each class (`ClassTransformer` → `PythonClass`).
5. Field and parameter **default values** go through
   `PythonEmitter._sanitize_literal`, which runs `ExpressionTransformer` on
   complex `[…]` / sentinel-bearing literals so nested Groovy maps become live
   Python dicts (not left for the compile sanitizer to comment as `# GROOVY:`).
6. For each method: unwrap outer `{…}` → `join_open_spans` (delimiter-aware
   logical-line join; see `docs/03_transformed.md`) → `ExpressionTransformer` →
   `JenkinsDSLTransformer` → `MethodTransformer.transform_body`. Expression rewrite protects triple-quoted
   blocks so named-arg `script.sh` / `self.script.sh(script: """…""")` stays intact
   for Jenkins DSL, which emits `# TaskStep` / `# | …` shell body lines (including `set +e`) and
   trailing kwargs. Method transform skips re-running expressions on those
   comment lines. `_is_valid_python_line` aggressively rejects Groovy leftovers:
   unmatched close delimiters (except when inside tracked paren/dict depth),
   shell `\$` fragments, trailing continuation operators, `=~` regex match,
   `.pass` keyword-as-attribute, and single-line Groovy `if (cond) return`.
   Named args are rewritten to kwargs before validity checks.
   `_comment_orphan_clauses` also tracks `match`/`case` stacks to comment out
   orphaned `case` clauses.
7. Emit class methods and top-level `vars/` functions. Supported operation bodies
   delegate to class-qualified factories, passing method arguments and captured
   instance attributes explicitly. Factories call `artifact_builder.build_artifact`
   with serialized operation data and the conversion's configured image.
8. Emit factories after classes and functions. Shell-only scopes create TaskSteps;
   methods with runtime data produce a self-contained Python Task script. Factories
   never execute commands, read files, or require a Jenkins controller. Unsupported
   operation methods retain a TODO and raise `NotImplementedError` before any dependent
   code can execute.
9. **Compile-and-fix sanitizer** (`PythonEmitter._sanitize_syntax`): after
   assembling the full source, rewrite invalid `\{` / `\}` escapes, then
   iteratively `compile()` and comment out or trim lines that cause
   `SyntaxError` **or** `SyntaxWarning` (e.g. `return` in `finally`). Handles
   orphaned `try:` blocks (inserts dummy `except Exception: pass`), trailing
   `+`/`\` continuations, and deep-indented orphan code above `def`/`class`
   boundaries. Iterates up to `max(200, line_count)` rounds. Warnings are
   caught so convert does not spam stderr. After sanitizer passes,
   `_drop_orphan_groovy_stubs` removes leftover `# GROOVY: else:` / `pass` /
   `except` / `finally:` / shell-closer stubs that the sanitizer may have
   re-commented after brace unwrap.
10. Write the unformatted source under `04_emitted/<python-relative-path>`.
   Marker totals for the conversion report are **not** taken here — they are
   counted from `05_final/` only (later stages may still rewrite the body).

## Failure semantics

Emit exceptions are **hard** failures: the file is marked `failed`, recorded on
`04_emitted`’s stage report, and the converter returns early for that file
(no `05_final` write for it).

## What “incomplete” means

Emitted methods are expected to return or construct Tekton abstractions
(`TaskDefinition`, …) rather than execute Jenkins. Parameters are declared
schemas, not bound secrets/workspaces. Gaps surface as structured Tekton stubs
(`# TaskStep.env |= …`, `# SecretRef(…)`, `# timeout=…`, …) or as
`# TEKTONIZE-TODO:` when the mapping is out of core scope (see step 3).

When method bodies reference Jenkins job params as `params.UPPER_SNAKE` or
`params['name']`, emit harvests those **names** into a module-level unbound
`_PARAM_SCHEMA = ParamSchema(required=[…])` (via `jenkins_bindings`). Values
are never read from a Jenkins controller or written into the Python. Nested /
camelCase `params.foo` map accesses are not harvested.

## Artifact construction and bindings

`TaskDefinition.requirements` describes external credential bindings, unresolved
container images and runtime capabilities. `bind_credentials()` returns a copy,
accepting each logical ID's Secret name and role-to-key mapping once. Only bound
credentials emit `secretKeyRef` or Secret volumes/mounts. Nested environment and
credential precedence is preserved. `SecretRef` likewise keeps unresolved
`envBindings` separate from complete, named `secretKeyRef` objects.

Generated factories call `apply_profile()` and `validate_artifact()` before returning
an artifact. `--bindings` / `Converter(binding_profile=...)` supply a version-1 map
with `credentials`, `images`, `capabilities` and `workspaces`. Credentials accept
only Secret names and role-to-key references, never secret contents. Image choices
replace logical container parameters; supplied capabilities resolve requirements.
Workspace settings name external slots and optional relative subpaths, not PVCs or
PipelineRuns. Applying the same profile again is idempotent; missing choices remain
requirements. `binding-requirements.json` supplies a profile template plus required
capabilities. `validate_artifact(..., require_bindings=True)` rejects remaining
requirements; ordinary conversion permits incomplete external bindings.

Runtime tasks require `python3`; YAML additionally requires `PyYAML`. A known image
is not evidence of these capabilities. UTF-8/ASCII/ISO-8859-1/UTF-16 variants and
Base64 file IO preserve content; JSON/YAML writes can return text. YAML writes
reject existing files unless `overwrite:true` is explicit; unsupported or conflicting
options remain blockers. `pwd` and
workspace-contained deletion run in the container. `withEnv` supports empty-value
unset and `PATH+NAME` prepend with restoration. Shell stdout/newlines, Java trim,
exit status, typed values and local cleanup are preserved. Runtime scripts embed
only the bounded evaluator and executor; they do not import tektonize.

Computed `withEnv` lists are validated as `NAME=value` strings before any enclosed
operation runs. They evaluate once and restore unset/prepended/overridden values at
scope exit. Source-known credential builders emit the same unbound Secret
requirements as literal bindings; finite branch builders emit ordinary Task edges.

Concrete list/map factory inputs use `value_transport.py` to preserve shared object
identity and typed map keys when embedded in a runtime Task. The decoder is included
in the script. Factory construction never mutates caller data. This input encoding
does not change the existing workspace result payload format. Mutating methods
coalesce sequential stages into one interpreter and reject parallel or cross-image
mutation, where separate JSON payloads could lose aliases.

Result liveness keeps internal values internal. Bounded controls use results;
unbounded/structured values use JSON workspace payloads and small path results,
with explicit Task parameter inputs and decoders. Payload paths include TaskRun UID
and task/variable identity. The reserved `.tektonize-data` directory persists for
the workspace lifetime and is preserved by root `deleteDir`; external storage
retention belongs to the invoker. Sequential distinct images use steps with typed
workspace state handoff. Cross-image policies, dynamic environment reevaluation,
unknown images and wrapper/control boundaries that cannot preserve semantics block.

Fragments retain generated Task definitions, dependency edges and native equivalent
`when` predicates. Complex parallel predicates get a boolean producer Task.
Sequential conditions/joins stay inside one interpreter. Finite source-known graph
loops expand with stable names and bounds; runtime-sized DAGs remain unsupported.
Nested sequential retry/timeout blocks retain the whole attempt/budget. A timeout
kills its shell process group and executes cleanup; task-level policy is used only
at an exact Task boundary. Ordered cleanup fits one Task; root graph lifecycle
cleanup may use `finally`.

Narrow `try/catch` supports source-known Exception/RuntimeException cases.
`catchError`/`warnError` require `catchInterruptions:false`; timeout interruption
handling remains unsupported. Modeled build/stage results are bounded outputs,
FAILURE fails after subsequent body work, and UNSTABLE retains a required caller
`status_policy`. This does not silently treat Jenkins status as Tekton success.

Semantic validation checks unique names, declared parameters/workspaces/results,
bindings, result producers and graph acyclicity. Source ownership and repair
attribution remain separate from API validity. No live-cluster validation is claimed.

Offline validation uses `tests/fixtures/tekton-v0.65.2/swagger.json`: the transitive
Task/Pipeline definitions from [Tekton v0.65.2](https://github.com/tektoncd/pipeline/blob/v0.65.2/pkg/apis/pipeline/v1/swagger.json),
with references from [Kubernetes v1.29.6](https://github.com/kubernetes/kubernetes/blob/v1.29.6/api/openapi-spec/swagger.json).
The source Tekton schema SHA256 is `345aafcc3f3bda0d4ab564fba19e8b90bd9a33a7a450977c3ba3f5911419fdc0`.
The fixture preserves source definition fields; external `metav1.Duration` and
`runtime.RawExtension` use their string/object wire types. Both upstream projects
license these schemas under Apache-2.0. These structural tests do not claim cluster
admission or execution validation.

## Downstream

Declarative methods emit `DeclarativePipeline.from_dict(...)`, with source and
lowered stage-body plans stored as data. Structure-only modules do not import
unconverted source dependencies to inspect that data. `build_stage_body` uses the
existing artifact builder and validator with explicit captured inputs; construction
never runs commands. Guard/preamble/agent/post semantics are not applied by this
isolated API. For supported sequential lifecycles, `build(inputs=...)` returns a
PipelineFragment with one runtime Task; `to_pipeline(inputs=...)` inlines that Task.
One interpreter preserves collection aliases and partial state across stages and
ordered post actions, without depending on failed-task results. Skipped stages
skip their post actions; post failures preserve the first error while later
conditions still run. Unsupported lifecycle directives keep both APIs blocked.
The external runtime image and workspace still require suitable bindings; this
does not provide cleanup after pod loss, forced cancellation or process death.
Parameter
declarations are also retained in `ParamSchema.declarations`; they do not bind
source defaults as job values. See [the migration plan](declarative/README.md).

The Declarative schema regression also supplies the documented string/array/object
wire schema for `v1.ParamValue`: upstream Swagger describes its Go struct instead
of its custom JSON encoding. Other pinned definitions are unchanged.

Step 5 runs **black**, writes `05_final/`, generates `__init__.py`, and
compile-checks the formatted tree.

The optional server-admission regression uses dry-run only and is skipped unless
both `TEKTONIZE_ADMISSION_CONTEXT` and `TEKTONIZE_ADMISSION_NAMESPACE` explicitly
select a disposable test target. It does not create resources or execute Tasks.
