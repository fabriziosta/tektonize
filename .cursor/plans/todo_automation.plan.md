---
name: Automate recoverable conversion TODOs
overview: Fix false TODOs first, then emit usable task objects and incrementally lower wrappers, runtime data flow, and pipeline graphs. Measure preserved behavior as well as remaining manual work.
todos:
  - id: baseline
    content: Run the current working tree on the neutral fixture and a larger local library; audit TODOs and commented stubs
    status: completed
  - id: quick-fixes
    content: Fix false Jenkins step matches, return ternaries, and relative input path flattening in separate small changes
    status: completed
  - id: honest-coverage
    content: Add structured unresolved-operation reporting and behavioral regression coverage
    status: completed
  - id: shell-task-objects
    content: Lower a narrow set of shell methods to real TaskDefinition and TaskStep factories
    status: completed
  - id: scoped-bindings
    content: Apply supported environment, directory, image, and credential scopes to task objects
    status: completed
  - id: local-wrappers
    content: Resolve source-available library wrappers using method bodies and bounded effect analysis
    status: completed
  - id: runtime-values
    content: Preserve shell results and workspace IO as runtime operations with explicit consumers
    status: completed
  - id: pipeline-graphs
    content: Build supported stage, parallel, conditional, retry, timeout, and cleanup graphs
    status: completed
isProject: false
---

# TODO automation implementation plan

Prepared 2026-11-19. Implementation verified 2026-11-19 for the supported
subsets and conservative boundaries described below.
The baseline is working-tree HEAD `1eaf56d` plus the 12 already-staged files
present at the start of this investigation. Those changes were preserved.

## Outcome

Users should receive usable Python factories for incomplete Tekton tasks and
fragments wherever source semantics are recoverable. A remaining issue should
identify a precise missing binding or unsupported operation. Changing a TODO
into a descriptive comment does not complete the conversion.

Start with small correctness fixes, then deliver a working shell-task slice.
Extend statement modeling only as each subsequent feature needs it; a complete
Groovy compiler is not a prerequisite.

## Measured baseline

- `make test`: **293 passed**. `make lint`: compileall, ruff, Black, and mypy passed.
- Neutral sample, using an absolute input path: **7/7 successful**, **6 TODOs**,
  **0 GROOVY comments**, approximately **0.24 seconds**.
- Larger local library: **134/134 successful**, **26 test files skipped**,
  **1,548 TODOs**, **220 GROOVY comments**, approximately **61.9 seconds**.
  All five stage reports contain zero failures. This corpus includes shared-library,
  Declarative, and Job DSL sources; its totals are not a scripted-only coverage rate.
- Python AST inspection of the larger final tree found **zero live constructor
  calls** to `TaskStep`, `TaskDefinition`, `TaskRef`, or `PipelineFragment`.
  There are 16 `ParamSchema` calls. Compile success currently says little about
  usable task generation.
- There are **940 selected structured-comment lines** outside the TODO metric,
  including 185 `TaskStep(script=...)` openers, 274 stage comments,
  148 pipeline-fragment comments, 99 error-policy comments, 74 artifact/report
  stubs, and 64 secret-reference stubs. These are line counts, not unique
  operations, and must not be added to TODOs as a semantic coverage denominator.

The largest observed TODO groups are:

- **461** structural library-wrapper markers, excluding closure-closer markers
  and the explicit core `withVault` case. Source-available wrapper analysis is
  the largest focused opportunity; this does not mean all 461 are automatable.
- **419** combined Job DSL / Declarative / GitSCM continuation markers.
  Classify the enclosing operation before prioritizing these: a continuation
  line is not a separate unsupported feature, and GitSCM is not Job DSL.
- **321** expression/control/statement residues, including 96 ternary markers,
  63 script-alias/statement-joining markers, 50 glued-control markers,
  and 37 orphan `elif` markers.
- **93** generic `convert method body` placeholders, often secondary symptoms.
- **58** JSON/YAML/file IO markers.

These groups describe current messages, not guaranteed removable counts. For
example, the 38 `input step` markers include false matches on strings; do not
classify all of them as manual approvals.

Local evidence, intentionally under ignored `output/` rather than committed
private fixtures:

- [Full-library conversion report](../../output/todo-plan-20261119-library/conversion_report.yaml)
- [Full-library audit](../../output/todo-plan-20261119-library/automation-audit.json)
- [Sample conversion report](../../output/todo-plan-20261119-sample-absolute/conversion_report.yaml)
- [Sample audit](../../output/todo-plan-20261119-sample-absolute/automation-audit.json)

The audit counts markers in `05_final` only, groups TODO messages before their
arrow/arguments, counts selected comment prefixes, and counts model call sites
with Python `ast`. Output artifacts are local evidence and are not portable
repository dependencies. Future metrics should come from source operations.

## 1. Immediate fixes: three small changes

### 1a. Match Jenkins calls, not words inside values

In [jenkins_dsl_transformer.py](../../src/tektonize/transformer/jenkins_dsl_transformer.py),
the `TODO_STEPS` loop searches for a word anywhere in a line. Reproduced cases:

```groovy
return config.get('path', 'input/config.yml')
return config.get('build', true)
def value = 'lock'
```

These become input/build/lock TODOs, often followed by an empty-method TODO.
Use token-aware call recognition that ignores quoted strings and comments,
supports bare and qualified Jenkins calls, and distinguishes assignments,
properties, map keys, and shadowing local/library methods. Reuse the same
recognition for diagnostics. Keep structural `with*`/`sh*` discovery and
message-only `--dsl-hints` behavior.

Acceptance: these ordinary expressions survive; real `input(...)`,
`script.build(...)`, and `lock(...) { ... }` remain identifiable. Cover command
syntax, multiline arguments, comments, escaped quotes, and identifiers that
contain step names. Test both the transformer and full generated method.

### 1b. Preserve a return statement around a ternary

In [expression_transformer.py](../../src/tektonize/transformer/expression_transformer.py),
`return value == null ? 'undefined' : value` currently places `return` inside
the Python condition and becomes a TODO. Separate the enclosing statement
from its expression and emit `return ('undefined' if value is None else value)`.
Keep the already-working assignment form. Parse delimiters and strings rather
than extending a line-wide regex to arbitrarily complex expressions.

Acceptance: evaluate generated neutral functions for both branches, null,
false, zero, and empty strings; preserve literal colons/question marks and
explicitly report unsupported nested cases. Do not claim all 96 ternary
markers are fixed by this narrow change.

### 1c. Normalize input paths before computing output paths

A run with `INPUT_DIR=./tests/fixtures/sample_lib` flattened all seven files
into each stage root; an absolute input preserved `src/` and `vars/`.
[discovery.py](../../src/tektonize/discovery.py) resolves discovered files,
while `Converter._make_file_work` compares them against an unresolved root
and falls back to the filename. Normalize consistently at the boundary.

Acceptance: relative/absolute inputs produce identical relative trees and
report paths; two input files with the same basename in different directories
remain distinct. This protects later source references and wrapper resolution.

Files/tests: the three modules above, `converter.py`, `tests/test_transformers.py`,
`tests/test_e2e.py`, and `tests/test_cli.py`, with README and corresponding stage
docs updated as required. Each fix can ship independently.

## 2. Make remaining work and semantic loss visible

Add structured operation issues alongside existing report fields. Proposed
fields: stable reason code, source file/span, owning method, operation kind,
disposition, unresolved dependency, and generated artifact reference.
Dispositions should distinguish converted operations, binding requirements,
unsupported semantics, and sanitizer recovery. Keep existing hard/soft failure
contracts and final-tree marker counts for compatibility.

Count structured stubs and unsupported enclosing blocks separately. Attach
continuation lines to their parent issue without discarding their source.
An unsafe block must carry its dependency failures to consumers, so code after
a dropped assignment cannot appear fully converted.

Add behavioral tests to supplement existing comment/compile assertions:

- The sample `BaseSteps.__init__` currently emits `pass`; instantiation leaves
  both `script` and `params_wrapper` absent.
- The sample `virtual_stage` loses its `finally`: a callback returning 7 returns
  7, but only the opening log is emitted. Test cleanup on return and exception.
- Cover Groovy implicit returns and safe local-name/attribute resolution before
  relying on helper methods to construct artifacts.

These are reproducible defects, not successful transformations. Fix narrow
supported cases; otherwise record the whole unsupported region explicitly.
Track sanitizer rewrites so passing `py_compile` cannot hide behavior removal.

Files: `converter.py`, `cli.py`, `markers.py`, `parser/ast_nodes.py`,
`emitter/python_emitter.py`, and report/e2e tests. Update docs 02–05 where their
contracts change. No new numbered conversion stage is needed.

## 3. First usable artifact: shell methods returning tasks

Introduce a small internal representation of supported operations, beginning
with a shell call, its arguments, and its source span. Build on
`MethodDecl.body_statements`; today extraction is shallow and the emitter
passes only raw body text through string transformers. Carry the operation
representation through class transformation to emission. Persist it in the
existing `03_transformed` output alongside the current summary.

For supported shell-only methods, emit an importable factory returning a
`TaskDefinition` containing ordered `TaskStep` objects. Begin with literal
single/multiline `sh` calls and a simple supplied script argument; preserve
shell text and the configured `--default-image`. Generate stable, valid,
collision-free task/step names. Preserve pure Python helpers as helpers.

Handle Groovy interpolation separately from shell expansion. Declare known
parameter references without loading Jenkins values. Preserve escaped shell
variables, arithmetic, heredocs, quotes, and command substitution byte-for-byte
except for documented interpolation/newline normalization. Do not run shell
commands while converting or while constructing these objects.

Acceptance: a neutral generated method returns the expected model and its
`to_dict()` contains the exact script, image, params, and workspace declaration.
Use object-level assertions, not a substring search that also matches comments.
The sample's two commented shell methods provide concrete initial targets;
the larger corpus's 185 shell openers are follow-up candidates, not a promise.
Assigned `returnStdout`/`returnStatus` calls remain unresolved until step 6.

Files: `parser/groovy_ast.py`, `parser/ast_nodes.py`,
`transformer/class_transformer.py`, `transformer/jenkins_dsl_transformer.py`,
`emitter/python_emitter.py`, and `tekton/task_definition.py`. Add focused neutral
fixtures and end-to-end factory tests; update README and docs 02–05.

## 4. Apply scopes and declare external bindings

Extend the operation representation with nested blocks and an explicit scope
stack. Lower literal `withEnv`, `dir`, and `sleep` first. Apply settings to the
correct enclosed steps, restore outer values on exit, and declare workspaces
used by working directories. Resolve a Jenkins `container('name')` through
the source pod template when available; a container name is not an image.

For credentials, preserve the Jenkins credential identifier, binding kind,
environment variable names, file mounts, and scope as logical requirements.
Users should supply the external secret mapping once; they should not manually
rebuild every surrounding task. Never fabricate a Kubernetes Secret name/key
or serialize an unresolved empty name as a deployable binding.

Before using current serializers as a target, repair relevant gaps with tests:
`TaskDefinition.volumes` is not emitted, `TaskStep.env_from_secrets` currently
serializes a list of strings, and `SecretRef` is a logical descriptor rather
than a ready-made Kubernetes env binding. Explicit env/key bindings need the
documented object shape. See [Tekton Tasks](https://tekton.dev/docs/pipelines/tasks/).

Acceptance: nested scope overrides/restoration, multiple bindings, unresolved
image/secret requirements, declared workspace paths, and exact serialization.
Validate supported artifact shapes against a pinned Tekton v1 schema; keep
logical unresolved requirements separate from serializable task fields.

## 5. Resolve library wrappers from their implementations

Index classes, methods, imports, inheritance, thin `vars/` entry points, and
statically resolvable receivers across the input library. Summarize supported
wrapper bodies: environment changes, credentials, shell calls, closure
invocations, and cleanup. Substitute arguments and captured values only when
their origin and scope are known. Reuse summaries at call sites.

Begin with a single method forwarding to `sh` and a wrapper applying `withEnv`
around one closure invocation. Then support combinations of already-lowered
operations. Bound recursion and detect cycles; dynamic dispatch, ambiguous
overloads, multiple/conditional closure calls, and unknown effects remain
explicit unresolved operations. Do not infer notification or cleanup semantics
from a method's name alone.

Acceptance: two differently named wrappers with the same body produce equivalent
task behavior; a similarly named wrapper with different effects does not.
Test cross-file calls, inherited methods, argument defaults, recursion, shadowed
bindings, and an unresolved callee. This targets the 461 wrapper markers while
keeping upstream code and fixtures vendor-neutral. `--dsl-hints` stays a
message overlay, not an executable mapping extension.

Files: parser/class metadata, a proposed focused library-index/operation-lowering
module under `transformer/`, the emitter, and neutral multi-file e2e fixtures.

## 6. Preserve runtime results and workspace IO

Model assigned `sh(returnStdout: true)` and `sh(returnStatus: true)` as runtime
values, with producers and consumers. Generate result writes and references,
or keep dependent operations in one task when that preserves semantics. Preserve
nonzero-exit behavior, trailing-newline/`.trim()` behavior, and stderr handling.
See [Jenkins shell step semantics](https://www.jenkins.io/doc/pipeline/steps/workflow-durable-task-step/#sh-shell-script)
and [Tekton task results](https://tekton.dev/docs/pipelines/tasks/#emitting-results).

Lower `readFile`, `writeFile`, JSON/YAML IO, and `fileExists` in the task's
workspace at runtime. Only demonstrably pure literal transformations belong
in the Python factory. The current `Path(...).exists()`/`json.load(open(...))`
rewrite can target the wrong filesystem if executed when building artifacts.
Emit required imports/dependencies for the chosen runtime and diagnose missing
runtime capability instead of assuming the default image contains it.

Acceptance: tests for producer/consumer order, successful/failing shell status,
stdout preservation, absent files, encodings, nested conditions, and no workspace
IO during conversion/factory execution. Verify generated pure helpers and
task serialization; use harmless generated scripts for isolated execution tests.
Do not leave live Python reads of variables whose assignments became comments.

The 58 IO TODOs and assigned shell calls are the initial cases. Unrepresentable
dynamic consumers remain one explicit dependency issue rather than broken code.

## 7. Build pipeline structure incrementally

Use the same operation representation and resolved calls to build a
`PipelineFragment`: stage tasks first, then static parallel branches and joins,
supported parameter/result conditions, and cleanup. Generate `TaskRef.run_after`
and data dependencies together, with tests for graph ordering and references.
This replaces stage/fragment comments with connected objects.

Keep semantic boundaries explicit:

- Jenkins `retry(N)` allows N total attempts; a corresponding Tekton task uses
  `retries=N-1` for positive N when the retry scope is exactly that task.
  Do not assign N retries to each child of a larger block.
  Evidence: [Jenkins retry implementation](https://github.com/jenkinsci/workflow-basic-steps-plugin/blob/master/src/main/java/org/jenkinsci/plugins/workflow/steps/RetryStepExecution.java)
  and [Tekton retries](https://tekton.dev/docs/pipelines/pipelines/#using-the-retries-field).
- Preserve timeout scope. Normalize days to hours; Tekton duration syntax does
  not accept the current stub's `d` suffix. Activity-based timeouts need an
  explicit unsupported requirement unless equivalent behavior is implemented.
  See [Tekton timeout format](https://tekton.dev/docs/pipelines/pipelines/#configuring-the-failure-timeout).
- `catchError`/`warnError` also affect Jenkins build/stage status; setting only
  `on_error='continue'` is insufficient for consumers of that status.
  See [Jenkins error handling](https://www.jenkins.io/doc/pipeline/steps/workflow-basic-steps/#catcherror-catch-error-and-set-build-result-to-failure).
- A local `try/finally` is not automatically pipeline-global cleanup. Use
  `finally_tasks` only when lifecycle and scope match; do not move an early
  resource release to the end of an unrelated pipeline.
- Restrict `when` to supported parameter/result conditions. The current raw
  Python `WhenCondition.expression` is not automatically valid Tekton syntax.

Acceptance: sequential/parallel graph fixtures, branch joins, nested cleanup,
failure paths, retry attempt counts, duration conversion, and unresolved
dynamic branches. Start with core scripted DSL. Full Declarative parsing is
a separately scoped feature, not a condition for delivering these improvements.

## Work that still needs external information

Extract whatever is known and request the smallest remaining input for:

- External secret names/keys, concrete workspace bindings, agent/image mappings,
  and catalog task versions or resolver configuration.
- Artifact storage and test-report publication. The 74 current artifact/report
  comments do not mean Jenkins archives or JUnit publishing are implemented by
  declaring Tekton results. Retain paths/options; require a publication provider.
- Checkout task resolution: a `git-clone` comment does not establish that such
  a task exists or define its parameter/workspace contract.
- Cross-job `build`, triggers, Job DSL, approval backends, locks, notifications,
  external Vault integration, and dynamic runtime-only Groovy behavior.

Do not require manual edits for literals, resolvable local wrappers, or
mechanical task wiring. Do retain explicit issues where an implementation or
external binding is actually missing. Complete bound `PipelineRun` generation
and Jenkins controller parameter-value loading remain outside this plan.

## Validation and rollout

For each independently reviewable change:

1. Add a neutral regression reproducing its exact defect or feature boundary.
   Assert observable behavior, model fields, dependencies, and unresolved
   requirements. Keep unsupported-call negative cases.
2. Run `make test` and `make lint`. Update README and affected step docs in the
   same change; the plan does not replace those design contracts.
3. Reconvert the neutral sample with an absolute input until step 1c is fixed:

   ```bash
   make convert INPUT_DIR="$PWD/tests/fixtures/sample_lib" OUTPUT_DIR=./output/todo-progress-sample
   ```

4. At feature milestones, reconvert the same larger local corpus to a new output
   directory. Keep corpus revision and working-tree state with the comparison;
   keep private source paths and examples out of upstream tests and defaults.
5. Compare semantic operations converted, remaining binding requirements,
   unresolved operations by reason, live model construction, and sanitizer
   recoveries. Preserve file/method/source coverage. Existing TODO/GROOVY and
   stub counts remain useful secondary signals, not the acceptance criterion.

The first milestone is steps 1–3: the demonstrated false positives and return
ternary work, paths remain stable, unresolved behavior is visible, and supported
shell methods return tested task objects. There is no credible corpus-wide
percentage-reduction promise until operation-level classification is available.


## Implementation verification — 2026-11-19

All eight milestones now have connected implementation and behavioral acceptance
coverage. This records the implemented supported subsets, not full Groovy or
Declarative conversion.

- The quote/delimiter scanner preserves original string interpolation and multiple
  statements. Factories bind arguments and captured fields, use distinct class/method
  names, and retain each converter's configured image. Simple implicit returns,
  constructor fields, local-call shadowing and source positions have regressions.
- The library index is used by both transform summaries and emitted class/vars
  factories. It resolves imports, inheritance, source wrappers, argument defaults,
  closure scope and cleanup with cycle/depth guards.
- Scopes produce environment/working-directory settings, source image selections
  and complete logical credential requirements. A single binding operation produces
  Secret key references and file mounts while retaining nested overrides.
- Shell output/status, UTF-8 file/JSON/YAML IO, existence checks and supported
  conditions execute inside Tasks. Runtime capabilities are explicit. Data crosses
  stages through results/parameters; JSON result encoding preserves value types.
- Pipeline fragments retain Task definitions and stage/parallel dependencies,
  exact one-Task retry/timeout policies and appropriately scoped cleanup. Unsupported
  policy scopes raise explicit blockers instead of moving effects or inventing refs.
- Reporting distinguishes actual lowering, bindings, unsupported comments and real
  sanitizer repairs. Source-method spans are separate from output line numbers.
  Incomplete operation methods raise `NotImplementedError` before dependent code.

Validation:

- `make test`: **359 passed**, including 45 new end-to-end automation cases and
  a hard-compile-failure reporting regression. `make lint`: compileall, Ruff,
  Black and mypy passed. Original staged changes remain staged and unchanged.
- Artifact shapes validate offline against pinned Tekton v0.65.2 v1 definitions
  with Kubernetes v1.29.6 dependencies. Local runtime execution tests cover stdout,
  exit status, files, JSON/YAML, cleanup and credentials. No cluster run was performed.
- Neutral sample: **7/7 successful**, **3 TODOs**, **0 GROOVY**, **2 factories**.
- Larger corpus: **134/134 successful**, **26 test files skipped**, **799 TODOs**,
  **182 GROOVY**, **5 factories**, **19 converted operation records**,
  **67 binding records**, **153 sanitizer recoveries**. Counts include legacy
  diagnostic records, so they are not a coverage denominator. In particular,
  **244 blocked-method diagnostics** consolidate incomplete bodies; their reduced
  marker counts must not be represented as successful conversions.

Final local evidence (ignored output, no private fixtures added upstream):

- [Sample report](../../output/todo-implemented-sample-final/conversion_report.yaml)
- [Sample audit](../../output/todo-implemented-sample-final/automation-audit.json)
- [Corpus report](../../output/todo-implemented-library-verified/conversion_report.yaml)
- [Corpus audit](../../output/todo-implemented-library-verified/automation-audit.json)
- [Revision and working-tree metadata](../../output/todo-implemented-library-verified/validation-metadata.json)

Remaining boundaries are explicit diagnostics: dynamic dispatch/branches and
ambiguous overloads, repeated/conditional closure invocation, unmodeled instance
state, unsupported encodings, conditional-only data producers, runtime IO inside
container scopes, structured-result graph conditions, multi-Task or nested policy
scopes, ordered multi-Task cleanup, and Jenkins build-status policies. These require
further semantic modeling rather than guessed behavior. External provider bindings,
Job DSL, full Declarative support and bound PipelineRuns remain outside this plan.


Follow-up planning: [Expand automatic lowering of scripted libraries](todo_automation_followup.plan.md)
prioritizes remaining declarations, expressions, wrapper composition and runtime scopes
using the measured first blockers. Its work items are pending.
