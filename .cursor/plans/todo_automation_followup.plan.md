---
name: Expand automatic lowering of scripted libraries
overview: Fix remaining semantic defects, then remove common declaration, expression, wrapper, runtime-scope and control-flow blockers using source-derived analysis and behavioral tests.
todos:
  - id: semantic-foundation
    content: Fix lexical dispatch and scope semantics; add stable operation identities, complete blocker reporting and result liveness analysis
    status: completed
  - id: values-and-locals
    content: Lower declarations, aliases, literal collections, property access and a bounded expression grammar with typed values
    status: completed
  - id: conditions-and-assertions
    content: Implement Groovy truth, short-circuit conditions, assertions and safe branch joins
    status: completed
  - id: wrapper-composition
    content: Bind named maps/defaults/closures, propagate wrapper return values and resolve provable instance state
    status: completed
  - id: runtime-and-bindings
    content: Support runtime IO in container scopes, appropriate data transport, workspace helpers and reusable binding configuration
    status: completed
  - id: finite-control
    content: Expand finite loops and repeated known closures, then preserve nested retry, timeout and cleanup scopes where representable
    status: completed
  - id: validation-and-reporting
    content: Validate generated semantics and pinned API contracts; compare source-operation coverage and identify the next blockers
    status: completed
isProject: false
---

# Follow-up TODO automation plan

Prepared and implemented 2026-11-19 after the first automation pass. The seven
bounded work packages below are complete; the delivery notes describe their tested
scope and retained boundaries. The original evidence and acceptance criteria remain
for traceability. This extends [todo_automation.plan.md](todo_automation.plan.md)
without promising a general Groovy/Jenkins compiler.

## Delivery notes

Implemented:

- One lexical call resolver for returned/assigned/ordinary calls; typed value AST,
  declarations/reassignment, block-local lifetime, source-proven aliases, maps/lists,
  safe navigation, Elvis/ternary, interpolation and bounded pure helpers. Pure loops
  retain values rather than becoming effect Tasks. Integer arithmetic is explicit;
  decimal arithmetic/division remains outside the accepted grammar.
- Typed truth/equality, lazy conditions, assertions, reachable branch joins, runtime
  graph predicates and native equivalent string-parameter conditions.
- Named-map/default/closure binding, wrapper result propagation, repeated/conditional
  captures, unique typed overload selection inside callers, and immutable receivers
  with source-known constant constructor assignments. Arbitrary constructors are
  never executed to discover state.
- Single-image runtime selection, sequential distinct-image steps, typed workspace
  handoff, live-output selection, large-payload path results, binary/codec IO,
  JSON/YAML return-text modes, `pwd`, guarded deletion and strict option handling.
- Declarative `--bindings` profiles, idempotent application, requirements templates,
  capability declarations and workspace slot settings. External values are supplied
  once; Secret contents are never part of a profile.
- Finite loops/branch maps, incremental graph expansion limits, sequential nested
  retry/timeout, process-group cancellation, ordered cleanup and a narrow explicit
  catch/status subset. Unstable Jenkins status remains a caller policy requirement.
- Stable operation IDs, source spans and wrapper/capture ownership, independent
  blocker/dependency records, attributed syntax and warning repairs, semantic graph
  validation, pinned offline API checks and an opt-in server dry-run admission test.

Evidence is recorded in the final verification section below. Source-known
operations are accepted only within the documented grammar; dynamic dispatch,
escaping callbacks, ambiguous public overloads, unknown injected receivers,
runtime-sized graphs and incompatible cross-image lifecycle boundaries remain
explicit blockers. These are retained acceptance boundaries, not silently skipped
operations. Full Declarative/Job DSL/provider integrations remain separately scoped.


## Objective

Convert more source-known behavior automatically. Users should supply external
choices once, while tektonize constructs the surrounding operations, dependencies
and bindings. Preserve explicit blockers when source or target semantics are not
known. Never execute the input Groovy or Jenkins steps during conversion.

The next substantial gain should come from ordinary declarations, expressions and
wrapper composition, rather than adding more step-name substitutions. The existing
lowerer rejects an entire method at its first unsupported statement.

## Evidence and limits of the baseline

The last validated corpus run contains 134 successful files, 26 excluded test
files, 5 artifact factories and 19 converted operation records. It also contains
244 blocked-method records, 216 legacy wrapper records, 182 Groovy residue records
and 153 sanitizer recoveries. These categories can overlap and are not a unique
source-operation denominator. Compile success is not semantic conversion success.

Reclassification of the **244 first blockers**:

- **182 unsupported statements**: 123 declaration/assignment-shaped statements,
  19 assertions, 13 field/assignment-shaped statements, and 27 other statements.
- **31 conditions** outside the current equality/inequality grammar.
- **16 values** outside the current scalar/reference grammar.
- **15 other blockers**: closure/dynamic calls, catch handling, overload/default
  resolution, missing producer information, and literal/list parsing boundaries.

These are opportunities, not predicted conversions. Removing a first blocker may
reveal another one later in the same method. In addition, all 153 sanitizer records
lack original-method/source-line attribution, and 5 blocked-method records lack
complete attribution. Improve these measurements before publishing coverage gains.

Evidence gathered for this follow-up:

- [Current corpus report](../../output/todo-implemented-library-verified/conversion_report.yaml)
- [First-blocker classification](../../output/followup-automation-audit/blocker-summary.json)
- [Ten neutral probe results](../../output/followup-automation-audit/neutral-probes.json)
- [Probe reproducer](../../output/followup-automation-audit/probe_reproducer.py)

At planning time, all ten probes were blocked: a script alias, a literal assignment, a map literal, an assertion, a truthy
condition, runtime IO in a known container, a finite loop, a named-map wrapper,
a wrapper result assignment, and Base64 file IO. Corpus counts above come from the
saved first-pass run; final reruns are recorded below. Output
links are local evidence; they are not portable test dependencies.

## 0. Correctness and traceability before broader lowering

**Priority:** P0. Start here; measurement and semantic defects must not become the
foundation for more accepted inputs.

1. Use one lexical call-resolution path for ordinary calls, returned calls,
   assignments and closure invocation. A neutral reproduction currently returns a
   Task for `return sh('echo unexpected')` even when the class defines its own pure
   `sh(String text)` returning `'local'`. `lower_statement` handles returned shell
   calls before consulting the library resolver. Fix the ordering, including
   parameter/local shadowing, qualified script calls and inherited methods.
2. Specify typed equality and null/boolean behavior once. Runtime conditions
   currently stringify both operands. Do not broaden the grammar on top of that
   shortcut. Preserve scalar types across factory inputs and runtime results.
3. Correct scoped environment behavior, including empty-value unset semantics;
   then add `PATH+NAME` composition and restoration. Keep credential precedence,
   nested directories and shell-vs-Groovy interpolation regressions intact.
4. Give source operations stable identities and exact spans. Carry provenance
   through wrapper expansion, class ownership, overload signatures, normalization,
   emission and sanitizer repairs. Retain method spans as an explicitly labeled
   fallback; do not report generated line numbers as source positions.
5. Report structured blockers from the operation analysis, independent of the
   emitter's token-name heuristic. Include the dependency/callee chain and
   distinguish independent blockers from consequences of the same missing value.
   Collect additional independent blockers without treating rejected code as live.
6. Export runtime values only when a return or downstream consumer requires them.
   The builder currently declares results for assigned runtime values indiscriminately.
   Keep internal data internal and record its type, producer, consumers and scope.

**Primary files:** `operations.py`, `library_index.py`, `artifact_builder.py`,
`runtime_executor.py`, `source_bodies.py`, `python_emitter.py`, `operation_issues.py`.

**Acceptance:** local `sh` returns `'local'`; explicit `script.sh` remains a Task;
returned and assigned calls follow the same resolver; environment unset/restoration
matches the documented contract; typed/null comparisons have truth-table tests;
source IDs survive formatting and wrapper expansion; unsupported indirect calls
cannot evade diagnostics; unused file contents do not become Task results; hard
compile failures still produce reports. Add a regression for every demonstrated bug.

## 1. Local declarations, aliases and bounded expression evaluation

**Priority:** P1. Depends on 0. Largest observed first-blocker group.

Introduce local binding/assignment operations and a small typed expression tree.
Reuse the quote-aware scanner for boundaries; avoid another collection of broad
regular-expression replacements. Distinguish conversion-known constants, factory
arguments, runtime values, source object references and unknown effects.

Support in small increments:

- `def command = 'echo hello'; sh(command)` and typed declarations; reassignment
  with correct lifetime and evaluation order.
- Source-proven aliases such as `def script = context.script`, `this.script`, and
  `script.env` / `script.params`. Propagate provenance, rather than granting any
  object named `script` Jenkins behavior.
- Lists/maps with explicit entries, property and bracket access, defaults, string
  concatenation and a deliberately bounded set of pure collection operations.
- Safe navigation, Elvis/ternary values and interpolation of supported expressions.
  Distinguish a missing key, null, false, zero and an empty string/collection.
- Source-defined pure helpers, analyzed recursively with the same cycle/depth
  limits; evaluate only known, side-effect-free expressions. Unknown calls remain
  blockers. Never use `eval`, import a generated module to discover values, or run
  arbitrary constructors during conversion.

**Primary files:** parser expression nodes, `operations.py`, a focused value/
binding analysis module, `library_index.py`, `artifact_builder.py`, runtime evaluator.

**Acceptance:** literal and alias probes yield the expected Task; map lookup and
interpolation preserve types; reassignments and shadowing do not capture other scopes;
factory arguments stay symbolic until factory invocation; workspace/environment
values are not read on the converter host; negative cases retain an exact blocker.
Add multiple-blocker fixtures showing that eliminating a declaration exposes, rather
than hides, an unsupported later operation.

## 2. Conditions, assertions and branch dataflow

**Priority:** P1. Depends on 1. Targets 31 condition and 19 assertion first blockers.

Add typed truth tests, `!`, `&&`, `||`, comparisons, null checks, nested `if`/`else if`
and assertions. Preserve short-circuiting: a skipped operand must not execute a
shell call, read a file or raise an exception. Assertions become validation operations
at the phase where their inputs exist; invalid input must fail before enclosed work.

Use native Pipeline `when` only for conditions with equivalent supported semantics.
For structured data or complex predicates, generate a runtime predicate producer
with an explicit boolean result, or retain the condition and its work in one Task.
Do not serialize arbitrary Python expressions as Tekton conditions.

Introduce branch joins for values assigned on all reachable paths. A value missing
on one path remains a blocker unless the source provides a default. Account for
return/throw paths and Task skipping; an unproduced result cannot be consumed merely
because its name was declared.

**Acceptance:** truth tables include null, false, zero, empty/nonempty strings and
collections; chained conditions short-circuit; assertions fail before side effects;
all-path assignments work; missing-path producers fail conversion explicitly;
structured JSON predicates work without stringifying types; skipped branches do not
cause invalid downstream result references.

## 3. Wrapper composition, results and source-known receivers

**Priority:** P1. Depends on 1; conditional closure support also depends on 2.

- Bind Groovy named arguments as the appropriate map parameter, including map plus
  trailing closure, defaults and explicitly passed closure values. The existing
  positional/arity-only matcher is insufficient for these source-known calls.
- Return a value/effect summary from each resolved method, not only a list of effects.
  Preserve `def version = readVersion()` when the wrapper returns shell stdout, and
  propagate status/file/JSON values through nested wrappers.
- Separate closure invocation, callee return and caller return. Track evaluation
  order and captures by binding identity, not just matching identifier strings.
- Resolve overloads only when argument arity/types/defaults prove a unique target.
  Use signature-qualified generated symbols; ambiguity remains an explicit blocker.
- Track constructor-injected aliases and fields initialized by source-known values
  or constructors. Interpret supported constructor assignments; do not instantiate
  arbitrary classes. A declared field type alone must not justify ignoring overrides
  or mutable/dynamic dispatch.
- Handle a statically known conditional/repeated closure after its control flow is
  represented. Keep escaping closures, delegation/metaprogramming and unknown
  callbacks unresolved.

**Acceptance:** named-map and wrapper-result probes produce usable artifacts;
multiple differently named wrappers with the same implementation behave equivalently;
source-different wrappers remain different; default and overload selection is stable;
callee returns do not skip caller work; repeated closures preserve effects and captures;
unknown injected receivers are diagnosed rather than guessed.

## 4. Runtime scopes, workspace data and mechanical bindings

**Priority:** P1 for a single known container and data transport; P2 for extensions.
Depends on 1–3 as needed.

1. Run runtime IO in a single source-resolved container by selecting that image for
   the generated interpreter step and retaining its capability requirement. A known
   image is not proof that Python or YAML support is installed.
2. For genuinely different container scopes, partition into steps/tasks with explicit
   handoff and scoped environment/credential settings. Preserve working directories,
   ordering, cleanup, failure behavior and object/string encodings. Diagnose a boundary
   that cannot retain those semantics.
3. Use Task results for bounded control data. Keep larger stdout/file/JSON payloads in
   task-local/shared workspace storage and pass stable references when crossing tasks.
   Plan storage lifetime, collisions, parallel branches and transport encoding; do not
   require a cluster feature flag merely to handle an ordinary large file.
4. Extend known IO options: Base64 read/write, explicitly supported text encodings,
   JSON/YAML text-return modes, `pwd` and carefully scoped workspace deletion. Define
   deletion relative to the runtime workspace and match symlink behavior before enabling
   it. Add codecs/options individually, never silently ignore unknown options.
5. Add a reusable declarative binding/profile file and machine-readable requirements
   template. Proposed CLI/API work should apply logical credential-to-Secret mappings,
   image choices/capabilities and workspace settings once across generated artifacts.
   Validate completeness and reject unknown fields. Keep provider choices and secret
   references separate from secret contents. `--dsl-hints` remains a message overlay.

**Acceptance:** known-container IO probe works; two-image fixtures preserve scope;
large-file tests avoid oversized results and preserve exact bytes; binary round trips
and supported encodings work; runtime capability gaps remain visible; no factory IO;
bindings can be applied repeatedly without changing output or duplicating mounts;
one supplied mapping binds all matching requirements, while omitted mappings are listed.

## 5. Finite control flow and lifecycle policies

**Priority:** P2. Depends on 1–4. Deliver independent slices.

- Unroll source-known finite lists/maps/ranges and finite branch maps with deterministic
  order/names and an explicit expansion limit. Expand `each`/similar forms only when
  closure semantics and collection contents are known. A source-defined finite graph
  should not require manual transcription into TaskRefs.
- Execute supported runtime loops inside a Task when that preserves the required
  image/workspace scope. Do not turn an arbitrary runtime-sized Jenkins graph into a
  claimed static Tekton DAG.
- Preserve nested retry/timeout scopes by executing the relevant sequential block
  together where possible. Keep task-level retries only where the retry boundary is
  exactly that Task. Do not distribute whole-block retries or timeout budgets across
  child tasks. Unknown/multi-image/parallel cancellation semantics need a separate
  representation or remain blocked.
- Combine ordered cleanup within one cleanup Task when its scope and image permit.
  Keep local resource release at its original lifecycle boundary. Test nested returns,
  exceptions, retry failures and timeout cancellation, not only successful ordering.
- Model supported `try/catch` and `catchError`/`warnError` as explicit execution outcome
  and build/stage status values. Start with a narrow source-known subset and no status
  consumers outside that modeled scope. A bare `onError: continue` is insufficient.

**Acceptance:** finite-loop probe converts; empty and repeated branches have stable
names and references; expansion limits diagnose instead of hanging; runtime loops do
not execute during conversion; retry tests count side effects/attempts; timeout tests
cover cancellation and cleanup; catch/status consumers observe the modeled outcome;
unsupported interruption and dynamic graph cases remain negative tests.

## 6. Validation, parser repair and rollout

**Priority:** continuous; acceptance gate for each preceding slice.

- Turn the neutral probes into committed regression tests as their fixes land, with
  generated-method/model assertions and isolated runtime execution where relevant.
  Include error paths, unsupported cases and absence of conversion/factory side effects.
- Keep the existing 359-test baseline green. Run `make test` and `make lint`; update
  README and affected `docs/0*.md` with implemented behavior in the same changes.
- Use a pinned Groovy semantics reference and, where practical, a sandboxed reference
  interpreter only for neutral pure-expression/control fixtures. Do not run a private
  shared library or Jenkins DSL to obtain values.
- Expand validation beyond JSON shape: declared parameters/workspaces/results, valid
  references, unique names, acyclic graph dependencies, source-to-output ownership and
  complete required bindings. Add a pinned admission/integration test job when its
  environment is available; schema validation alone is not controller validation.
- Trace the 153 sanitizer recoveries back to specific normalized source constructs.
  Group root causes and fix supported maps, calls, clauses and implicit returns before
  sanitization. Avoid expanding ad hoc repair heuristics or claiming all recoveries are
  addressable until attributed. Measure actual repairs, including warning repairs.
- Rerun the same corpus at each feature milestone. Record source revisions, worktree
  state, unique source operation IDs, methods becoming usable factories, remaining
  first/all blockers, required bindings and sanitizer changes. Count a reduction only
  when behavior is represented; changing, collapsing or suppressing comments is not
  conversion progress. Do not promise a percentage based on the current 244 records.

## Delivery order and first milestone

Start with 0, then 1, 2 and 3. They form the highest-evidence improvement path.
Implement 4's single-container support and binding template independently where
possible; defer multi-container partitioning and 5's policy handling until typed
values and scope boundaries are reliable.

First acceptance milestone: lexical dispatch defect fixed, useful source attribution,
literal/alias/map declarations accepted, truthy conditions/assertions accepted,
named-map wrappers and returned runtime values connected. Every corresponding neutral
probe must return a validated artifact with its intended behavior. Re-audit the corpus
then, before ranking the newly exposed blockers. Follow with runtime/container/data
transport work, then finite control and policy scopes.

## What code can automate after an external choice

The mapping mechanism, generated binding templates, dependency wiring, requirement
validation and provider adapters are implementable. Actual Secret names/keys, approved
images, storage/report destinations, notification/approval/locking services and target
cluster capabilities must come from supplied configuration or source evidence.

Full Declarative parsing, Job DSL/job-invoker conversion, arbitrary metaprogramming,
and complete bound PipelineRuns remain separately scoped projects. They are not
impossible to implement, but adding them now would distract from the measured scripted
library blockers. Leave unsupported cases explicit and add dedicated plans if pursued.

## Primary semantic references

- [Groovy 2.4.21 semantics](https://docs.groovy-lang.org/docs/groovy-2.4.21/html/documentation/core-semantics.html): assignments, truth, control flow, coercion and optional returns; newer Groovy features require a deliberate compatibility decision.
- [Jenkins basic steps](https://www.jenkins.io/doc/pipeline/steps/workflow-basic-steps/): environment scopes, file encodings, retry/timeout and build/stage status behavior.
- [Tekton Task results](https://tekton.dev/docs/pipelines/tasks/#emitting-results): data transport limits and workspace alternatives; select a pinned target capability profile during implementation.
- [Tekton Pipelines](https://tekton.dev/docs/pipelines/pipelines/): result dependencies, conditionals, task retries, timeouts and finally tasks.


## Final verification

- All ten neutral probes now return artifacts. Behavioral tests cover their intended
  effects, failure paths, scope restoration, typed data, wrapper returns and absence
  of converter/factory IO.
- Required repository checks: `make format`, `make test`, `make lint` and
  `git diff --check`. **419 passed, 1 skipped**; lint and whitespace checks pass. The skip is the
  opt-in server-admission test.
- The optional server-admission test is skipped unless an explicit disposable
  context and namespace are supplied. No private source/generated library or live
  cluster workload is executed by the corpus audit.
- [Full-library report](../../output/followup-implemented-library/conversion_report.yaml),
  [operation audit](../../output/followup-implemented-library/automation-audit.json),
  [source revisions and verification metadata](../../output/followup-implemented-library/validation-metadata.json).
- [Neutral sample report](../../output/followup-implemented-sample/conversion_report.yaml)
  and [audit](../../output/followup-implemented-sample/automation-audit.json).

Final corpus: **134/134 files compile**, 26 test files excluded, **17 artifact
factories** (first-pass baseline: 5), and 65 pure helpers. There are 89 converted
operation records representing 83 unique source IDs. The neutral sample compiles
7/7 files with 3 artifact factories, 2 TODO markers and no Groovy residue.

The final report has 1,235 TODO markers and 116 Groovy comments. The TODO increase
reflects explicit rejection of uncertain receivers/callbacks and unsupported numeric
semantics; it is not claimed as conversion progress. There are 3,817 independent/
dependency analysis records representing 3,119 source IDs, all with source spans.
Sanitizer repairs are now 102 syntax errors (baseline: 153) plus 20 newly counted
warning repairs. Root causes: 41 collection, 46 expression/statement, 34 clause/
indentation and 1 interpolation repair. All repairs have owner names; **two legacy
repair spans remain explicitly unavailable**. Further parser repair for those
constructs is a remaining diagnostic limitation, not fabricated source attribution.

The first follow-up milestone had 14 factories and 73 converted operation records.
The final audit counts unique source IDs separately from expansion records and
artifact factories and pure helpers. TODO totals are not a conversion percentage: additional
fail-closed diagnostics intentionally replace uncertain legacy behavior.

The runtime IO contract also follows the documented
[Jenkins Pipeline Utility Steps](https://www.jenkins.io/doc/pipeline/steps/pipeline-utility-steps/)
options, including return-text exclusivity and explicit YAML overwrite.
