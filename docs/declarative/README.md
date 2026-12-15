# Declarative migration plan

The target is Python that describes Tekton artifacts. Conversion must work from
the supplied source: no predetermined stage names, service classes, helper-method
allowlists, product-specific fixtures, or assumptions about the number of stages.
Steps 1–3 capture structure and build isolated stage bodies. Steps 4–5 now include
a bounded source receiver resolver and a sequential lifecycle implementation.
Complete execution is available only when `model.execution["status"]` is
`supported`; unhandled dependencies and directives keep it blocked.

## Implemented milestone: steps 1–3

### 1. Record the source baseline and dependencies

Every conversion writes `source-manifest.json`, including with
`--no-intermediates`. It records SHA256 hashes of the actual Groovy input and
referenced available resources, plus a combined source-set hash. Stage 2 parses
the same captured input as stage 1. This fingerprints uncommitted changes as well
as committed source; it does not modify the input repository or pin its Git HEAD.

The manifest records imports, method/constructor signatures, parenthesized call
references and constructor candidates. Literal argument types can flag a
signature requiring review, but do not prove Groovy overload/coercion behavior.
Per-method references have body-relative lines plus `body_start_line`. The
reference inventory is syntactic evidence, **not a resolved transitive call
graph**. The additional per-model dependency graph in step 4 records the source
targets actually reached by lowering, including command-style calls.

Literal `libraryResource(...)` references are checked within the input library's
`resources/` directory. Missing, dynamic, unreadable and out-of-library references
are recorded without guessing a replacement. Resource contents are hashed, not
copied into the manifest. Resolve source incompatibilities and missing resources
against the intended library version before production migration.

### 2. Capture Declarative structure

`transformer/declarative.py` detects unqualified `pipeline { ... }` calls inside
shared-library methods. It uses the existing quote-aware scanner; braces and
keywords inside shell strings are not interpreted as directives. Known local
methods/parameters named `pipeline` retain their existing lexical meaning.

Generated entry points return `DeclarativePipeline`. The model retains:

- The original method body, signature, source hash and directive source spans.
- Preamble and trailing statements, agent/options/environment, arbitrary nested
  stage structures, `steps`, `script`, conditions and stage/pipeline `post` blocks.
- Unknown directives and helper calls as source data with diagnostics.
- Structural stage identities independent of display names; repeated and dynamic
  stage labels do not collapse into one stage.

The same model is persisted under `data.declarative_pipelines` in stage 3 JSON.
The conversion report adds `declarative_pipelines` summaries with separate
structure and execution statuses and supported/total stage-body counts. Existing
file `status: success` continues to mean emission/compilation succeeded; it does
not mean the migrated pipeline can run. A captured directive is not counted as an
executed or semantically converted operation.

### 3. Preserve parameters and build an executable body

`ParamSchema.declarations` and `model.parameter_declarations` preserve declared
parameter types, descriptions, defaults, choices, original expressions and source
locations, including unused parameters. Literal values and source-known static
final initializers can be inspected as metadata. Dynamic expressions remain
unresolved. Unknown parameter extensions remain explicit source metadata rather
than being assigned a guessed type.

Source defaults do not become job values or automatic Tekton defaults. Conversion
never queries a Jenkins controller or executes a parameter expression.

An isolated stage body uses the existing operation lowerer, lexical helper
resolver, artifact builder, binding profiles and semantic validator. Shell
stdout, trimming, interpolation, failure propagation and supported runtime IO
are reused rather than reimplemented for a specific pipeline.
Native `script` closures retain their lexical scope through the same operation
model, rather than being flattened or replaced by string rewriting.

```python
# Obtain this from the generated entry point, using its generated module name.
model = generated_entrypoint()
for stage in model.stages:
    print(stage["id"], stage["name"], stage["status"], stage["required_inputs"])

# Choose an identity reported above. Supply the captured values it declares.
task = model.build_stage_body(
    stage_id,
    inputs={"deployment": {"host": "example.invalid"}},
)
print(task.requirements)
task_yaml_data = task.to_dict()
```

`build_stage_body` explicitly builds **only the selected steps body**. It does not
run the method preamble or implement its agent, guard, options, post actions,
cross-stage state or outer wrappers. Caller arguments to the generated structural
entry point are not implicitly bound. Images, credentials, workspaces and runtime
capabilities still require bindings. `to_pipeline()` raises `NotImplementedError`
when the complete lifecycle cannot be lowered; unsupported bodies also fail closed.

## Follow-up milestone: bounded steps 4–5

### 4. Resolve dependencies and cross-stage state

Implemented:

- Typed local `new` receivers with source-known arguments, field-assignment
  constructors, `this`/`super` delegation and inherited initialization/methods.
  Final or private/protected fields with no other writers, nested source objects
  and pure expression getters can prove factory-created service targets.
  Interface-typed injection resolves the actual source-created implementation.
- Private lazy caches with an exact null/truth guard, one source constructor
  assignment and a return of that same cache. Repeated getter reads preserve
  identity; constructors must have no runtime effects and other cache writers or
  custom truth methods block. Arbitrary class and method names work.
- Inspection-only factory contracts with constructor signatures/delegations and
  lazy getter targets/arguments, including when the caller has a signature mismatch.
  Constructor diagnostics include candidate signatures and provided types.
- Constructor, delegation, getter and resolved method edges in `model.dependencies`, including
  command calls. Blockers retain dependency chains where expansion reaches a
  callee. This is a partial reachable graph, not resolution of arbitrary dispatch.
- Live scalar/map/list values and aliases across sequential stages in one runtime.
  Preamble initialization, empty values and map merge semantics reuse the existing
  value interpreter. A skipped producer does not create an external input.
- A single `when { expression { ... } }` guard per stage using the existing bounded
  expression/helper runtime. Skipped stages do not run their steps or stage post.
- Boolean parameter transport decoded before the preamble; declared parameters
  exported to the environment. Source defaults still never become job values.

Still pending:

- Runtime constructor arguments, effectful initialization, general mutable caches
  and runtime-injected object graphs. These require runtime object/state lowering;
  effects must remain at their original call site, including inside lazy guards.
  Ambiguous overloads, receiver rebinding/shadowing and object escape block safely.
- Static factory methods that build and mutate runtime configuration objects,
  arbitrary inheritance/trait behavior and dynamic dispatch. Source-known receiver
  chains above do not imply support for every factory implementation.
- Expanded guard grammar (`allOf`, `anyOf`, branch/change conditions) and arbitrary
  closure/object dispatch. Keep unproven edges explicit.
- Splitting shared mutable state across Tasks while preserving alias and failure
  semantics. Current stage boundaries are logical, not separate Tekton Tasks.
- Direct script/Jenkinsfile discovery and entry-point handling; current analysis
  targets shared-library methods, not standalone job invokers.

**Acceptance:** producer/consumer artifact tests pass for success, skipped stages,
empty values and failures, without fabricated inputs or silently dropped work.

### 5. Implement lifecycle and integrations

Implemented:

- Sequential stages with literal pipeline/stage environment scopes and ordered `always`,
  `aborted`, `failure`, `success`, `unstable`, `unsuccessful`, `cleanup` conditions.
  Conditions are ordered by Jenkins semantics, independent of source order.
- The first failure is preserved, later post conditions still run, and later
  stages are skipped after an unhandled stage/post failure. Supported `catchError`
  policies preserve their modeled build/stage status and binding requirements.
- Partial map/list state remains live for cleanup when a command fails before a
  result is produced. There is no failed-task result dependency to suppress post.
- `build(inputs=..., binding_profile=...)` returns one Task inside a PipelineFragment;
  `to_pipeline(...)` serializes it. Suitable image capabilities, workspaces and
  credentials remain required bindings. `agent any` uses this external execution
  environment; other agent directives require adapters.

Still pending:

- Overall timeout/interruption/cancellation policy, including pod loss and forced
  process termination. Current cleanup covers failures in the live interpreter;
  it is not durable cleanup after the execution environment disappears. `options`
  and scripted timeout scopes remain blocked in complete lifecycle plans.
- Agent/pod-template adapters, computed environment initialization/failure handling,
  environment credential helper calls, checkout,
  SSH agents, artifacts, test reporting, notifications and other external plugins.
  Existing `withCredentials` requirements are reused. Plugin names alone never
  prove an equivalent effect or grant an implementation.
- Parallel/matrix execution, nested stages, history-dependent post conditions,
  triggers, tools, job properties and additional stage policies.

The ordering and first-error behavior follow the
[Jenkins syntax reference](https://www.jenkins.io/doc/book/pipeline/syntax/#post)
and [Declarative interpreter](https://github.com/jenkinsci/pipeline-model-definition-plugin/blob/master/pipeline-model-definition/src/main/resources/org/jenkinsci/plugins/pipeline/modeldefinition/ModelInterpreter.groovy).
Ordered cleanup stays in the same runtime rather than becoming independent
[Tekton finally tasks](https://tekton.dev/docs/pipelines/pipelines/#adding-finally-to-the-pipeline).

**Acceptance:** injected stage/post failures preserve finalization order, failure
status and cleanup behavior. No missing-result dependency suppresses cleanup.

### 6. Validate complete pipelines and expand coverage

- Incrementally migrate only reachable helpers, using neutral regression fixtures.
- Run `make test` and `make lint`; update the existing stage docs and this plan.
- Validate generated Task/Pipeline shapes against the pinned schema, then target
  cluster admission, then controlled execution with real bindings.
- Compare expected artifacts, test outcomes and cleanup against the source run.
  Report offline, admission and execution validation separately.
- Expand the supported grammar from observed source constructs and semantics;
  never introduce per-product method or pipeline allowlists.

**Acceptance:** the selected entry point has no unresolved execution blockers,
produces equivalent observable outputs and cleans up correctly. Passing Python
compilation or offline schema validation alone is insufficient.

## Using the complete sequential factory

```python
model = generated_entrypoint()
print(model.execution["status"])
for blocker in model.execution["blockers"]:
    print(blocker["node_id"], blocker["message"])
for dependency in model.dependencies:
    print(dependency)

# Source method arguments and instance captures require explicit inputs. params.*
# remain unbound Tekton parameters unless supplied explicitly here.
fragment = model.build(inputs={"configuration": {"mode": "test"}})
pipeline_yaml_data = fragment.to_pipeline()
```

Resolve missing source files/resources and constructor signature mismatches first.
Then follow reachable dependency chains, add generic lowering/adapters with neutral
behavioral tests, and rerun conversion. Never replace an unproven service with a
guessed implementation merely to make the status supported.

For blocked factories, inspect contracts without attempting execution:

```python
contracts = [d for d in model.dependencies if d["kind"] == "factory_contract"]
for contract in contracts:
    print(contract["target"], contract["status"])  # inspection_only
    print(contract["constructors"], contract["lazy_getters"])
```

An invalid constructor call remains blocked; the converter does not change the
input library, invent missing configuration arguments or coerce an incompatible
literal to a source object. The contract helps identify the dependencies to migrate
after the source API and caller agree.

## Verification for this milestone

`tests/test_declarative.py` covers structural preservation, unknown dependencies,
parameter metadata, nested/repeated stage labels, explicit captured inputs,
runtime shell verification outcomes, source-known helpers and shadowing, source
fingerprints, source-default nonexecution and resource requirements. The operation
scanner also preserves an empty Groovy map `[:]` as a positional argument rather
than misidentifying it as a named argument. Runtime checks use controlled local commands; they
do not contact live endpoints, provision infrastructure or send notifications.

`tests/test_declarative_execution.py` executes the generated runtime for success,
skipped stages, Boolean transport, aliases, partial failure, post-condition errors,
environment restoration, closure-local return and stage/build status. It also
tests factory getters, constructor effects, initializer blocks, receiver ambiguity
and unsafe producer joins. Complete Pipeline serialization is checked with the
pinned schema and its documented ParamValue wire-type overlay. Cluster admission
and controlled execution with real external bindings remain pending.

`tests/test_source_factories.py` executes generated artifacts for constructor
delegation, inherited initialization/methods and injected concrete/interface
receivers. It checks cache identity, invalid-call contract inspection, constructor
completeness, delegation cycles, competing writers and extra getter/constructor
effects. Unsupported cases stay blocked rather than dropping initialization work.
