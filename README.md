# tektonize

Convert Jenkins shared-library Groovy into Python that describes **incomplete**
Tekton Task definitions and composable pipeline fragments.

## TL;DR

Supported scripted methods now return usable Task or Pipeline factories. Shell,
scopes, typed local values and collection mutations, source-resolved wrappers,
runtime IO, bounded control flow, and source-known stage builders are lowered
automatically; external bindings and unsupported semantics remain explicit.
Declarative methods retain an inspectable Python model and parameter metadata.
Supported sequential pipelines now build one Task that preserves shared state,
guards and ordered post actions. Unproven dependencies and unsupported lifecycle
features remain blocked. See the [migration plan](docs/declarative/README.md).

Quick start if you only want to convert a library:

```bash
git clone <repo-url> tektonize
cd tektonize
make install && eval "$(make activate)"

tektonize convert --input-dir /path/to/your-jenkins-shared-library
```

Or with podman (build once, mount the library read-only, write results to `./output`):

```bash
git clone <repo-url> tektonize
cd tektonize
make image   # or: podman build -t tektonize:latest -f Containerfile .

mkdir -p output
podman run --rm \
  -v /path/to/your-jenkins-shared-library:/input:ro \
  -v "$(pwd)/output:/output:Z" \
  tektonize:latest convert \
    --input-dir /input \
    --output-dir /output
```

Results land in `./output/<UTC-timestamp>/` by default (local install), or in the
host directory you mount as `--output-dir` (podman example above writes into
`./output/`):

| Path | What you want |
|------|----------------|
| `05_final/` | Formatted Python + Tekton abstractions |
| `conversion_report.yaml` | Overall status, source operation IDs/spans, blockers and repairs |
| `binding-requirements.json` | External requirements and an editable binding profile template |
| `source-manifest.json` | Input/resource hashes, signatures, references and dependency preflight |
| `<stage>/conversion_report.yaml` | Failures for that stage (parse, emit, compile, …) |

Override the output location with `--output-dir`. `convert` / `convert-file` always
print the conversion report at the end. Pipeline design details live in
[docs/](docs/).

## What It Does

`tektonize` parses Groovy sources from a Jenkins shared library and produces:

- **Python modules** mirroring the original folder structure (`src/`, `vars/`)
- **Tekton Task definitions** — reusable, parameterized tasks (one per step method)
- **Pipeline fragments** — ordered task lists with `when` conditions for each scenario
- **Parameter schemas** — declared but unbound params that a job-invoker converter can fill in
- **Declarative models** — directive trees, dependency evidence, isolated stage-body
  factories and bounded sequential lifecycle factories

The output is intentionally **incomplete** — it covers the shared-library half only.
A separate converter (or manual work) can compose these fragments into full Tekton
`PipelineRun` YAML by adding parameter values, triggers, and workspace bindings.

**Jenkins controller/job parameter values are never loaded or substituted.** Convert keeps
`params.FOO` / `env.BAR` as references, harvests UPPER_SNAKE `params.*` *names*
into an unbound `ParamSchema`, and leaves binding concrete values to a future
job-invoker (or manual PipelineRun work). Do not feed a Jenkins controller’s
global/job parameter map into `tektonize convert`.

## Scripted vs Declarative Pipelines

`tektonize` accepts any Jenkins shared-library Groovy tree; it does **not** reject
Declarative Pipelines. In practice it is **tuned for scripted-style shared libraries**.

**Works well (primary target):**

- `src/` classes and step factories
- Thin `vars/*.groovy` entry points with `def call(...)`
- Bodies using `script.sh()`, `script.stage()`, bare `sh` / `echo` / `stage`,
  `withCredentials`, and similar scripted DSL

**Declarative migration support:**

- Methods containing `pipeline { }` produce `DeclarativePipeline`: an inspectable
  directive tree with original source, stages, conditions, post blocks and diagnostics.
- Parameter declarations retain types, source defaults, choices and unresolved
  expressions as metadata, including parameters not directly referenced in the body.
- `build_stage_body(stage_id, inputs=...)` creates an isolated Task for a supported
  steps body. It does not implement the preamble, agent, guards or post lifecycle.
- `build(inputs=...)` returns a PipelineFragment for a supported sequential lifecycle;
  `to_pipeline(inputs=...)` serializes it with an inline Task. One runtime preserves
  cross-stage maps, aliases and partial state for ordered cleanup. Check
  `model.execution` for its status, required inputs and source-scoped blockers.
- Typed local constructors, `this`/`super` delegation, inherited injected receivers,
  pure getters and bounded private lazy caches resolve from supplied source when
  receiver identity and initialization are proven. `model.dependencies` records
  resolved calls and inspection-only factory contracts. Constructor candidates and
  getter targets remain visible even when an incompatible call blocks execution.
- Unknown helpers/directives remain explicit. No library-specific method names or
  stage layouts are assumed. Agent adapters, timeout policies, parallel/matrix
  stages and history-dependent post conditions still block lifecycle conversion.

| Style | Expectation |
|-------|-------------|
| Scripted shared lib (`src/` + `vars/`, `script.*` / builders) | Primary target — best fit today |
| Declarative `pipeline { }` in shared-library methods | Structural model; supported sequential lifecycles execute in one Task |
| Declarative with logic inside `script { }` | Supported isolated bodies reuse scripted lowering; unresolved bodies retain blockers |

The [Declarative migration plan](docs/declarative/README.md) records implemented
steps 1–3, the bounded implementations of steps 4–5, and remaining rollout work.

## Prerequisites

- Python 3.10+
- pip

Optional (container image):

- podman or docker

## Installation

Installations always use a local virtualenv (`.venv/`). The Makefile creates it
if missing and runs `pip` only inside that environment.

```bash
git clone <repo-url> tektonize
cd tektonize

# Create .venv (if needed), install the package, activate in this shell
make install && eval "$(make activate)"

# Or with dev dependencies (pytest, coverage, ruff, mypy)
make install-dev && eval "$(make activate)"
```

`make` cannot change your current shell’s environment by itself, so
`eval "$(make activate)"` (or `source .venv/bin/activate`) is required once
after install. If the venv is already active, `make install` says so and skips
the reminder.

Or call tools via the venv without activating:

```bash
.venv/bin/tektonize --help
.venv/bin/pytest -v tests/
```

Makefile shortcuts:

```bash
make install       # create .venv + pip install -e . + tektonize --help
make install-dev   # create .venv + pip install -e ".[dev]" + tektonize --help
make activate      # print source line — use: eval "$(make activate)"
make test          # run pytest inside .venv
make convert       # run tektonize from .venv (set INPUT_DIR=...)
make image         # build container image (IMAGE=tektonize:latest)
```

### Container image

```bash
# Build
podman build -t tektonize:latest -f Containerfile .
# or: make image

# Convert a library (mount host paths into /work)
podman run --rm \
  -v /path/to/my-jenkins-shared-library:/input:ro \
  -v "$(pwd)/output:/output:Z" \
  tektonize:latest convert \
    --input-dir /input \
    --output-dir /output
```

`ENTRYPOINT` is `tektonize`; pass any subcommand (`convert`, `convert-file`, `report`, `--help`).

## Usage

### Convert an entire shared library

```bash
tektonize convert \
    --input-dir /path/to/my-jenkins-shared-library
```

By default, outputs go to `./output/<UTC-timestamp>` (for example
`./output/20261016T112045Z`). Pass `--output-dir` to override, or
`--in-place` to write stage dirs (`01_raw_ast/` … `05_final/`) and reports
directly into `--input-dir` (overrides `--output-dir`).

Optional flags:

- `--dsl-hints PATH` — YAML/JSON map of `stepName -> TEKTONIZE-TODO` message
  text only (does not change matching). See
  [examples/dsl-hints.example.yaml](examples/dsl-hints.example.yaml).
- `--default-image IMAGE` — default container image for `TaskStep`
  (default: `ubuntu:22.04`).
- `--bindings PATH` — reusable YAML/JSON profile of Secret references, images,
  declared image capabilities and workspace slots. Unknown profile fields fail
  validation. `binding-requirements.json` contains a `profile` template and the
  outstanding `requirements`; fill its profile section and save that section as
  the file passed to `--bindings`. Empty Secret/image placeholders are deliberately
  invalid. Capability lists start empty: requirements do not prove image contents.

Source-available wrappers are resolved through their implementations, imports,
and inheritance, with argument/default binding and bounded recursion. Unresolved
`with*` / `sh*` calls retain structural diagnostics; names never imply effects. Details: [docs/03_transformed.md](docs/03_transformed.md).

While converting, the CLI prints each pipeline step with a short description and
how long it took (for example `01_raw_ast — parse Groovy CST (tree-sitter)  3.2s`).
The same timings appear in the conversion report under `stage_timings_seconds`.

**Test Groovy is never converted** (under `test/` / `tests/`, or names like
`*Spec` / `*Test`). See [docs/00_discovery.md](docs/00_discovery.md).

This produces intermediate stage directories plus summary reports:

```
output/20261016T112045Z/
├── 01_raw_ast/ … 05_final/   # one directory per pipeline stage
├── conversion_report.yaml    # overall counts + stage_summaries
└── <stage>/conversion_report.yaml
```

Stage meaning, soft vs hard failures, and report fields are documented in
[docs/](docs/). Intermediate directories mirror the input library layout.

### Convert a single file

```bash
tektonize convert-file \
    --input /path/to/my-jenkins-shared-library/src/mylib/config/DeploymentType.groovy
```

`convert-file` refuses test Groovy (same rules as batch convert) and exits
non-zero without writing conversion output. Use `--in-place` to write into the
discovered shared-library root instead of `./output/<UTC-timestamp>`.

### Control intermediate output

```bash
# Only write specific stages (e.g. raw AST + final Python)
tektonize convert --input-dir ... --stages 01_raw_ast,05_final

# Production mode — only final output, no intermediates
tektonize convert --input-dir ... --no-intermediates
```

### Conversion report

`convert` and `convert-file` always print the report when they finish. To re-print
it later for an existing run directory:

```bash
tektonize report --output-dir ./output/20261016T112045Z
# or: make report OUTPUT_DIR=./output/20261016T112045Z
```

Example:

```
Conversion Report (2026-10-16T08:09:51+00:00)
  Total files:  42
  Succeeded:    42
  Failed:       0
  Skipped tests: 8
  TEKTONIZE-TODO markers (05_final): 120
  GROOVY comments (05_final): 45

Stages:
  Stage                                              Time  Failed
  ─────────────────────────────────────────────────  ────  ──────
  01_raw_ast — parse Groovy CST (tree-sitter)        20.2s       0
  02_typed_ast — extract typed AST (classes/methods) 10.4s       0
  …
  total                                              46.6s       -
```

`TEKTONIZE-TODO` marks Jenkins DSL / Tekton gaps; `# GROOVY:` marks body lines
left as unconverted Groovy (search final output with `rg '# GROOVY:'`).

### Inspect intermediates

```bash
# Pretty-print the typed AST for a specific file
cat output/02_typed_ast/src/mylib/config/DeploymentType.json | python -m json.tool

# Diff typed vs transformed AST
diff output/02_typed_ast/src/mylib/steps/provisioner_steps.json \
     output/03_transformed/src/mylib/steps/provisioner_steps.json
```

## Makefile Targets

Local targets create/use `.venv/` automatically (override with `VENV=...`).

```bash
make install       # Create .venv + install package + show tektonize --help
make install-dev   # Create .venv + install package (dev) + show tektonize --help
make activate      # Print activation command — eval "$(make activate)"
make test          # Run the test suite in .venv
make lint          # Guardrails: compileall + ruff + black --check + mypy
make format        # Auto-fix with ruff --fix + black in .venv
make convert       # Run conversion via .venv/bin/tektonize (set INPUT_DIR=...)
make report        # Print report (set OUTPUT_DIR=./output/<run>)
make image         # Build container image (does not use .venv)
make clean         # Remove output/, build artifacts, and caches (keeps .venv)
```

Example:

```bash
make convert INPUT_DIR=/path/to/my-jenkins-shared-library
```

## How Conversion Works

Each `.groovy` file goes through discovery, then a 5-stage pipeline. Intermediate
directories under the run’s output folder mirror the input library layout.

```mermaid
flowchart TD
  input["Jenkins shared library<br/>src/ + vars/*.groovy"]
  walk["Walk input tree<br/>discover .groovy files<br/>(skip test/ + *Spec/*Test)"]
  parse["1. Parse<br/>tree-sitter CST"]
  extract["2. Extract<br/>typed AST nodes"]
  transform["3. Transform<br/>typed values · lexical scopes<br/>Declarative structure · sequential lifecycle<br/>source dependencies and blockers"]
  emit["4. Emit<br/>pure helpers + artifact factories<br/>binding profile + semantic validation"]
  format["5. Format<br/>black + __init__.py"]
  final["05_final/<br/>Python modules with<br/>Tasks / fragments / Declarative models / schemas"]
  reports["conversion_report.yaml<br/>binding-requirements.json"]
  manifest["source-manifest.json<br/>input hashes and dependency preflight"]

  input --> walk --> parse --> extract --> transform --> emit --> format
  format --> final
  format --> reports

  parse -.-> out1["01_raw_ast/"]
  extract -.-> out2["02_typed_ast/"]
  extract -.-> manifest
  transform -.-> out3["03_transformed/"]
  emit -.-> out4["04_emitted/"]
  format -.-> out5["05_final/"]
```

### Design docs (per step)

| Step | Doc |
|------|-----|
| Index + glossary (AST, CST, DSL, …) | [docs/README.md](docs/README.md) |
| 0 — Discovery (skip tests) | [docs/00_discovery.md](docs/00_discovery.md) |
| 1 — Parse (CST → `01_raw_ast/`) | [docs/01_raw_ast.md](docs/01_raw_ast.md) |
| 2 — Extract typed AST → `02_typed_ast/` | [docs/02_typed_ast.md](docs/02_typed_ast.md) |
| 3 — Transform → `03_transformed/` | [docs/03_transformed.md](docs/03_transformed.md) |
| 4 — Emit Python → `04_emitted/` | [docs/04_emitted.md](docs/04_emitted.md) |
| 5 — Format + reports → `05_final/` | [docs/05_final.md](docs/05_final.md) |

### Incomplete conversions

Constructs that cannot be cleanly converted are marked with `# TEKTONIZE-TODO:`
(easy to search: `rg 'TEKTONIZE-TODO' output/<run>/05_final`). Unconverted Groovy
may also appear as `# GROOVY:` comments (`rg '# GROOVY:'`). The conversion report
prints both counts when non-zero. Details are in the design docs above.

Supported method bodies produce class-qualified `build_*_task()` factories and
thin class methods or `vars/` functions that return `TaskDefinition` or
`PipelineFragment`. Factories only construct descriptions; they do not execute
shell commands or access the build workspace.

- Shell calls preserve quoting, interpolation, stdout, exit status and `.trim()`.
- `withEnv`, nested `dir`, `sleep`, source pod-template images and credentials
  retain scope. Logical credential IDs are separate from Kubernetes Secret names.
- Local declarations and assignments, lists/maps, property/index access, safe
  navigation, Elvis/ternary expressions and bounded pure operations retain types.
  Lexical declarations remain local to their blocks. Pure helpers use the same
  explicit evaluator; the converter never evaluates input source code.
- Map property writes and list/map indexed writes preserve aliases and evaluation
  order. Collection mutation, shallow `clone`, typed `each`/`collect`/`findAll`/
  `collectEntries` closures, bounded casts/type tests and common string operations
  use the same data interpreter. Concrete factory inputs preserve shared list/map
  identity. Custom object setters and decimal arithmetic remain unsupported.
- Nested source helper and IO calls execute in order, including inside lazy
  conditions. Computed `withEnv` lists execute once at scope entry and restore the
  prior environment. Source-known helpers can build credential descriptors and
  finite parallel maps, including maps filled by indexed assignments. Runtime
  credential IDs, runtime-sized graphs and builders that mutate external data
  retain explicit blockers.
- Source-resolved wrappers support named maps, defaults, returned values, repeated
  and conditional known closures, imports and inheritance. Proven argument types
  can select an overload within a caller; ambiguous public overloads stay blocked.
- File IO supports UTF-8, ASCII, ISO-8859-1, UTF-16 variants and Base64. JSON/YAML
  support text-return writes; `pwd` and workspace-contained `deleteDir` run only
  inside the Task. Runtime images require `python3` and, for YAML, `PyYAML`.
- Truth tests, typed comparisons, short-circuit conditions, assertions and bounded
  loops execute inside a Task. Source-known graph loops expand deterministically
  (1,000 entries per loop, 10,000 expanded operations); runtime-sized DAGs stay blocked.
- Sequential image scopes can use separate steps with workspace state handoff.
  Policies crossing incompatible image/control boundaries remain explicit blockers.
  Methods with mutable aliases keep sequential stages in one interpreter; mutation
  across images or parallel Tasks remains blocked until transport can preserve it.
- Nested sequential retry/timeout blocks keep their entire lifecycle together.
  Timeouts kill the shell process group and run local cleanup. Ordered cleanup
  remains in one Task; a root graph lifecycle can use Pipeline `finally`.
- Narrow `try/catch` and `catchError`/`warnError` with `catchInterruptions:false`
  preserve modeled outcomes. Build/stage results are explicit bounded outputs;
  `UNSTABLE` still requires a caller status policy because Tekton has no equivalent.

Only values returned or consumed downstream become outputs. Unbounded stdout,
file and structured data use JSON payloads in the reserved
`.tektonize-data/<TaskRun UID>/` workspace directory; Task results carry small
paths. Payloads persist for the workspace lifetime, so the job invoker owns their
retention. `deleteDir` preserves this internal transport directory at the workspace
root and never follows links outside the workspace. Ordinary local data stays in
memory. No cluster feature flag is needed for large payloads.

Inspect `artifact.requirements` and supply credential mappings once:

```python
bound = artifact.bind_credentials({
    "logical-login": {
        "secret_name": "ci-login",
        "keys": {"usernameVariable": "user", "passwordVariable": "password"},
    }
})
# TaskDefinition: bound.to_dict()
# PipelineFragment: bound.to_pipeline() includes the generated taskSpecs.
```

Requirements also appear in `tektonize.dev/requirements` annotations. Missing
container images become required image parameters. Credentials never receive
invented Secret names or keys. These remain incomplete artifacts requiring
workspace, parameter and infrastructure bindings before execution.

Structured `operation_issues` distinguish converted operations, required bindings,
unsupported operations and sanitizer recoveries. Converted counts come from live
lowering decisions; commented stubs never count as converted. Source spans identify
original operations where available, with labeled method/class fallbacks; output
line numbers are separate. Stable IDs and dependency chains survive wrapper
expansion. Independent analysis blockers and actual syntax/warning repairs are
reported even when no Jenkins step name appears in the method. Unsupported operation
methods raise `NotImplementedError` with a TODO instead of executing an incomplete
producer/consumer chain. Legacy expression conversion still retains diagnostic stubs.

Dynamic dispatch, escaping callbacks, arbitrary constructors, unknown injected
receivers, ambiguous public overloads, runtime-sized graphs, activity timeouts and
cross-image policy/cancellation semantics remain explicit gaps. Declarative support
is bounded to the sequential subset documented in the migration plan. Job DSL,
external notification/approval/locking providers and bound PipelineRuns remain
outside this conversion scope. Generated artifacts are checked for declared
parameters/workspaces/results, valid references, unique names and acyclic graph
dependencies. Offline pinned-schema and runtime tests do not constitute cluster
admission validation.

## Running Tests

```bash
make install-dev   # once — creates .venv and installs pytest
make test

# Or via the venv directly
.venv/bin/pytest -v tests/
.venv/bin/pytest -v tests/test_transformers.py
```

Artifact tests validate against vendored Tekton v0.65.2 v1 OpenAPI definitions
with Kubernetes v1.29.6 dependencies. This checks supported serialized shapes;
it does not substitute for Tekton admission validation or a cluster execution.
