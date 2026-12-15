# Step 3 — Transform (Groovy → Python / Tekton shapes) → `03_transformed/`

**Purpose:** Describe the **semantic rewrite** from Groovy/Jenkins idioms to
Python and Tekton-oriented abstractions. Transformers live under
`src/tektonize/transformer/` and are applied primarily while emitting (step 4);
this stage’s on-disk folder currently stores a **summary snapshot** for tracing.

**Primary code:**
- `transformer/name_converter.py` — identifiers and file names
- `transformer/type_mapper.py` — Groovy/Java types → Python types
- `transformer/class_transformer.py` — enum / interface / class → Python shapes
- `transformer/expression_transformer.py` — Elvis, safe-nav, GStrings, …
- `transformer/method_transformer.py` — `self`, body lines, getters/setters
- `transformer/import_transformer.py` — package imports → Python imports
- `transformer/jenkins_dsl_transformer.py` — Jenkins **DSL** → TaskStep / stubs / TODOs
- `transformer/jenkins_bindings.py` — Pipeline global binding names + unbound `params.*` harvest

**Output directory:** `03_transformed/` (JSON summary: source path, class names,
import count, top-level method names, and `lowered_operations` for methods
whose bodies lower to supported shell/scope ops)

## Acronyms for this stage

| Term | Meaning here |
|------|----------------|
| **DSL** | Jenkins Pipeline Domain-Specific Language (`sh`, `echo`, `stage`, …). |
| **AST** | Transformers operate on typed AST nodes from step 2 (and on method body text). |
| **ABC** | Target for Groovy `interface` → Python `ABC`. |
| **POJO** | Target for simple classes → `@dataclass`. |
| **TEKTONIZE-TODO** | Marker left when a construct cannot be mapped cleanly. |

## What each transformer family does

### Name conversion

- `PascalCase` type/file names → `snake_case` Python modules
  (`DeploymentType.groovy` → `deployment_type.py`).
- `camelCase` members → `snake_case` where rewritten (declarations /
  method names). **Attribute access** in method bodies may stay camelCase
  (valid Python; often Map/YAML keys such as `config.unsupportedVersions`)
  and must **not** be commented as `# GROOVY:` solely for that reason.

### Type mapping

Examples: `String` → `str`, `boolean`/`Boolean` → `bool`, `Map` → `dict`,
`List<X>` → `list[X]`, `void` → `None` in return positions (see `TypeMapper`).

### Class transformation

- `enum` → Python `Enum`
- `interface` → `ABC` with `@abstractmethod`
- Ordinary classes / POJOs → `@dataclass` when they look like data holders;
  otherwise plain classes with methods

### Expression transformation

- `?:` (Elvis) and ternary → Python conditionals. Assignment
  (`lhs = cond ? a : b`) and return (`return cond ? a : b`) keep the statement
  wrapper outside the Python condition (`return (a if cond else b)`). Nested
  ternaries and arms with typed decls/`return`/blocks stay
  `__TEKTONIZE_TERNARY_TODO__` / method-body TODOs. Literal `?`/`:` inside
  string arms are preserved via string-aware parsing.
- `?.` safe navigation → guarded access patterns / comments
- `"${x}"` GString → f-strings where recognized; shell-escaped `\${VAR}` stays
  a plain string (`"${VAR}"`), never invalid `\{VAR}`
- `null` → `None`, `this.` / bare `this` → `self`, `instanceof` → `isinstance`
- Groovy map literals → Python dicts (identifier **and** string keys):
  - `[:]` → `{}`
  - single-line `[a: 1, b: 2]` → `{"a": 1, "b": 2}`
  - string keys: `['total': 0]` / `['ui-controller': […]]` → dicts
  - multiline / nested maps rewritten recursively (`return [`, assignments,
    nested value maps, **and class/field defaults** via the emitter)
  - bare keys stay camelCase (quoted) for Map/YAML fidelity; already-quoted
    keys (including hyphenated names) are kept; line structure, `//`
    comments, and trailing commas are preserved
- Named args inside `(…)` → Python kwargs:
  `choice(name: 'X', choices: ['a'])` → `choice(name='X', choices=['a'])`
  (dict entries inside `{…}` are untouched)
- Collection / Map idioms:
  - `map.containsKey(k)` → `(k in map)`
  - `map.getOrDefault(k, d)` → `map.get(k, d)`
  - `map.putAll(other)` → `map.update(other)`
  - simple `.each { x ->` / `.each { k, v ->` → `for` loops
  - `list << x` → `list.append(x)`; `{…} << expr` / `ident << {…}` → `{**…, **expr}`; `mapA + mapB` / `map + {…}` → `{**a, **b}`
  - Elvis `?: [:]` → `or {}`; `(expr) ?: default` → `(expr or default)` (before ternary)
  - `x ==~ /re/` / `x ==~ "…"` (dotted LHS ok) → `re.match(…)`; GString `f` not applied for bare regex `$`; no `ff"` on re-entry
  - `coll.collect { it.prop }.join(sep)` → `sep.join(it.prop for it in coll)`
  - Typed locals with nested generics (`Map<String, List<Map>> name =`) → `name = …`
    (requires whitespace on **both** sides of `+`; shell lines like `set +e` /
    builtin LHS names are never rewritten)
  - Triple-quoted `"""…"""` / `'''…'''` blocks are left untouched by GString
    rewrite (avoids mangling `script: """` into `script=""f"`)

### Method transformation

- Inject `self` for instance methods
- Strip `@NonCPS` (Jenkins **CPS** opt-out) from the Python view
- Convert or comment body lines; wrap unconverted Groovy as `# GROOVY: …`
- Local / parameter camelCase names rewritten to snake_case on **declarations
  and bare uses** (e.g. `commandLogName` → `command_log_name` in assignments,
  `if`, returns, and f-string `{…}` interpolations). Locals are discovered from
  the original Groovy body (before Jenkins `sh` rewrite can drop
  `def exitCode = script.sh(`). Attribute access (`config.commandLogName`) and
  string map keys (`"archiveLog"`) stay camelCase
- Validity checks do **not** treat camelCase `.attr` access as Groovy leftover
  (that was a false positive for Map keys / unconverted field names)
- Do **not** flag mid-identifier PascalCase substrings via `[A-Z]\w*(` —
  that falsely rejected `getOrDefault`, `putAll`, `checkProvisionInventory`;
  `Yaml()`-style constructors stay live Python after `new` strip
- Allow **line-start** `PascalCase(` as live Python (entry-point / constructor
  calls such as `BuildPipeline(config)`, `Yaml()`); mid-identifier
  matches remain rejected only via other Groovy indicators
- Skip re-running `ExpressionTransformer` on already-emitted `# TaskStep` /
  `# | …` / TODO / GROOVY lines (prevents shell `set +e` → map-merge)
- After map→dict rewrite, accept `return {`, quoted `"key":` entry lines, and
  `}` / `},` closers as live Python; still reject unconverted `return [`
- Track paren/bracket depth so multiline `raise Foo(`, call args, and closers
  `)` / `])` stay live; orphan closers at depth 0 are still dropped
- Absorb orphan punctuation (`""")`, `}})`, `}}`, `}) {`, stub `pass` /
  `else:`) that only closes a prior `# GROOVY:` / `# TEKTONIZE-TODO:` /
  `# TaskStep` line or a finished live dict entry / statement
- Revive `# GROOVY: else:` to live `else:` when a matching live `if` exists at
  the same indent
- After stripping the method’s outer `{…}`, **uniformly dedent** the body (min
  indent of non-empty lines) so sibling statements are not left nested under the
  first `if` / `for` (a plain `strip()` only fixed the first line)
- Ensure block bodies / indent clamps so emitted Python is more likely to compile
- Leave `pass  # TEKTONIZE-TODO: …` when no valid body lines remain

### Import transformation

- Map Groovy/Java import paths to Python module paths for **library** packages
- Skip pure Jenkins / Groovy runtime imports that have no Python equivalent

### Logical-line spanning (before line-oriented rewrite)

`PythonEmitter._transform_method_body` first **unwraps** the method’s outer
`{…}` (`MethodTransformer._unwrap_method_body`), then runs
`parser.span_join.join_open_spans` **before** expression / Jenkins DSL / method
transformers. Joining before unwrap treated the leading `{` as an open map span
and flattened entire method bodies into meglines.
A string- and comment-aware scanner joins unfinished spans onto one line:

- Call / map-arg: unbalanced `(` or `[` (e.g. `foo([` … `])`)
- Map/dict literal: unbalanced `{` that is **not** a block opener (`) {`, `else {`, …)
- `if` / `for` / `while` conditions split across lines

Triple-quoted regions keep their newlines; a bare `"""` / `'''` opener after a
wrapper is not pulled into the preceding call span (TaskStep path owns sh bodies).
This reduces mid-span `# GROOVY:` map-entry cascades without minifying whole methods.

### Jenkins DSL transformation

| Jenkins | Typical mapping |
|---------|-----------------|
| `sh` / `script.sh` / `self.script.sh` | `# TaskStep(script=…)` (multiline `"""` bodies consumed; named-arg `script: """` / `script="""` form + trailing kwargs / `)`; optional `exitCode =` assignment) |
| `echo` / `script.echo` / `self.script.echo` | `print(…)` |
| `error` / `script.error` / `self.script.error` | `raise RuntimeError(…)` |
| `stage` / `script.stage` / `self.script.stage` / `builder.stage` | `# --- Stage: … ---` (any args) |
| `self.script.junit` / `archiveArtifacts` / `stash` / `unstash` / `cleanWs` | `# TaskDefinition.results` / `# WorkspaceRef` stubs (paths/names left for humans) |
| Bare `script.readJSON` / `fileExists` | live `json.loads` / `Path(…).exists()` (simple args); mid-expression stays TODO |
| `script.writeFile` / `readFile` / `writeYaml` / … | `# TaskStep(script=write_file …)` / `# read_file(…)` stubs |
| Mid-line `script.string` / `usernamePassword` / `file` / `sshagent` | `# SecretRef(secret_name='', keys=[…])` stub; closure tails absorbed |
| `script.dir` / `dir('…')` | `# working_dir=…` |
| `stagesClosure={` | `# PipelineFragment task sequence:` |
| leftover `}) {` after with* map-args | `# TEKTONIZE-TODO: …` |
| `obj.method({…})` dict-arg calls | live Python when valid; else `# TEKTONIZE-TODO: call-with-map …` absorbing map-entry/closer GROOVY cascades |
| `builder.buildAndExecute(` / failed `foo(` openers | `# TEKTONIZE-TODO: call-with-args …` absorbing the argument/closure tail (prevents emit compile-sanitizer GROOVY cascades) |
| `(self.)?script.env.FOO` / `script.env[…]` / `script.currentBuild` | rewritten to live `env.FOO` / `env[…]` / `currentBuild` (bindings policy; no value substitution) |
| `script = context.script … script.stage('X')` / embedded `script.stage('X')` | `# --- Stage: X ---` when literal; else TODO megline |
| other `script.*` / `self.script.*` | `# TEKTONIZE-TODO: script.* Jenkins binding` |
| `withCredentials` | `# SecretRef(secret_name='', keys=[…])` + `# TaskStep.env_from_secrets=[…]` (`secretName` never invented) |
| `withEnv(['K=V', …])` | `# TaskStep.env \|= {…}` |
| `catchError` / `warnError` | `# on_error='continue'` |
| `timeout(time:, unit:)` / `retry(N)` | `# timeout='Nm'` / `# retries=N` |
| `parallel` | `# PipelineFragment parallel: sibling TaskRefs` |
| `container('img')` / `podTemplate` | `# TaskStep.image=…` (full pod template not converted) |
| `node('label')` | comment that Tekton schedules pods (label not applied) |
| `httpRequest` | `# TaskStep(script="curl …")` stub (auth/body not inferred) |
| `libraryResource` | `# WorkspaceRef/ConfigMap stub` |
| `sleep` | `# TaskStep(script="sleep N")` |
| `ansiColor` / `timestamps` | informational comment (no `TEKTONIZE-TODO`) |
| `checkout` / GitSCM (`$class: 'GitSCM'`) | `# TaskRef(task_ref='git-clone')` (+ literal url/revision when present) |
| Any `with\w+` / `sh\w+` closure opener (structural; not a product allowlist) | `# TEKTONIZE-TODO: <name> → Tekton wrapper…` early; notification/failure wrappers also get `# PipelineFragment.finally_tasks` stub; map-arg tails / `}) {` absorbed; following `"""` → `# TaskStep`; shell lines → `# \|`; optional `--dsl-hints` only changes the message text |
| `stageWrapper('Name')` | `# --- Stage: Name ---` |
| Category-C `TODO_STEPS` (`build`, `withVault`, `input`, `slackSend`, `lock`, …) | `# TEKTONIZE-TODO: …` only for **real calls** (bare/qualified/`script.`/command-style). Words inside strings, comments, map keys, property access, or longer identifiers (e.g. `config.get('path', 'input/config.yml')`, `def value = 'lock'`) are **not** matched. |
| `return script.choice/buildDiscarder/parameters/…` Job DSL helpers | `# TEKTONIZE-TODO: script.<step> → Job DSL / Tekton param` |
| `(context.)?script.params` | rewritten to live `params` (names only) |
| Leaked shell `START=$(date…` / `END=` / `print($((…))` / ansible / `source` outside TaskStep | `# \| …` (TaskStep script fragment) |
| Ternary arms with typed decls / `return` / blocks / `valueOf… if {` meglines | `# TEKTONIZE-TODO: ternary-with-decls …` |
| Groovy `switch (expr) { case … default: }` | live `match expr:` / `case …:` / `case _:` (orphan `case` without switch still TODO) |
| Simple `m.collectEntries { k, v -> [(k): v] }` | `{k: v for k, v in m.items()}`; complex bodies still TODO |
| Legacy fallback: `pipeline {` / `namespaces {` / `stages {` / `post {` / `always {` / `steps {` / `script {` / Job DSL `description = '''…'''` | `# TEKTONIZE-TODO: … (not converted)` when not handled by the dedicated Declarative model; nested body absorbed until brace depth returns to 0 |

Unsupported steps are never silently dropped; they become searchable TODO
markers (`tektonize.markers`).

### Expression / method polish (brace maps, glued controls, `<<`, collect)

- Unquoted brace maps `{ deploymentType: X, … }` get quoted keys (string-aware,
  only when the `{…}` starts with a map entry — not control bodies).
- `{} + pipeline_params` / `mapA + mapB` → `{**{}, **pipeline_params}`-style merges.
- `list << f"…"` → `list.append(f"…")`; `map << call(…)` → `map.update(call(…))`.
- Glued `for x in xs:stmt` / `if cond:stmt` (no space after `:`) are split into
  header + indented body; multi-stmt residue becomes one TODO.
- `if (cond) { stmt }` one-liners split to `if cond:` + indented body; multi-stmt
  brace-if residue becomes TODO.
- `collect { "…/${it}" }` / `.map(lambda it: f"…{it}"}` close braces string-aware
  so f-string `{it}` is not corrupted to `{it)`.
- Thin vars `def some_pipeline_*(…):` stay live (`def x =` still flagged as Groovy).
- Pre-parse safe-nav `((lambda _o: getattr(_o, …) …))` expansions are allowlisted
  in method-body validity checks when delimiters are balanced.
- Bare `"""` / `'''` delimiters stay live so `x = """` … `"""` assignments close
  (commenting the closer as `# GROOVY: """` opens a string and the emit sanitizer
  cascades GROOVY across the file).
- While a live `x = """` assignment is open, body lines (YAML/shell/prose) stay
  live string content — never `# GROOVY:`.
- Juxtaposed typed locals (`String a = … String b = …` / `def x = … def y = …`)
  are split before validity checks.
- Orphan `# GROOVY: elif …:` is revived when a live `if` matches indent; otherwise
  `# TEKTONIZE-TODO: orphan elif`. Nested `def foo(self,…):` inside a method body
  becomes `# TEKTONIZE-TODO: nested method decl` (AST bleed).
- `map.findAll { k, v -> cond }` → dict comprehension; simple
  `collectEntries { k, v -> [(k): v] }` → `{k: v for k, v in m.items()}`;
  complex `collectEntries` / half-emitted `.filter(lambda it: k, v ->` → one TODO
  (not a GROOVY cascade).
- Groovy `switch (expr) { case … default: }` → live `match expr:` / `case` /
  `case _:` (orphan `case` without a switch opener still TODO-absorbed).
- `x++` / `x--` → `x += 1` / `x -= 1`; `list << f"…"` → `list.append` (trailing
  `}` noise stripped). `@Library` inside f-strings is not flagged as Groovy `@`.
- Assignment ternaries `lhs = cond ? a : b` → `lhs = (a if cond else b)` (the
  `=` is not swallowed into the condition). Residue `lhs = mid else rhs`
  (missing `if`) is revived when `mid` is a simple name, else one TODO.
- Split-ternary TODO `… if` plus following `lhs = cond else rhs` are rejoined
  into one live ternary.
- Numeric `+` (`i + 1`, `result.pass + result.fail`) stays arithmetic; map
  `+` / `results + [k: v]` still becomes `{**…}`.
- `xs.find { pred }` → `next((x for x in xs if pred), None)`; `=~` →
  `re.search`; `x[0..-n]` → Python slice; `m[k]++` → `m[k] += 1`.
- `def x = script.sh( script="""` span-join meglines become `# TaskStep` +
  `# |` body (typed/`def` prefix allowed on the opener).
- Job DSL `definition {` / `buildDiscarder` / `stages[…] = {` / leftover
  `with*` GROOVY spans collapse to one `# TEKTONIZE-TODO` each.
- Emitter post-sanitize reclassifies field-default dict peels, shell
  fragments (`# |`), Job DSL leftovers, and prose/help text out of
  `# GROOVY:` (TODO / `#` / `# |`) so class-level literals are not counted
  as conversion failures.

### Jenkins global bindings (names only)

`transformer/jenkins_bindings.py` lists well-known Pipeline script globals
(`params`, `env`, `currentBuild`, `scm`, `docker`). Method-body validation still
masks `binding.attr` for those globals when needed; camelCase / UPPER_SNAKE
attribute access is otherwise left as live Python (not `# GROOVY:`).
`(self.)?script.env` / `script.currentBuild` are rewritten to those globals
before validity checks (see table above).

Convert does **not** accept or substitute Jenkins global/job parameter *values*.
Concrete binding is out of scope (job-invoker / manual PipelineRun).

## Operation lowering and library resolution

Before emission, `LibraryIndex` indexes all parsed classes, imports, inheritance,
and `vars/` entry points. Method analysis is shared by stages 3 and 4, even with
`--no-intermediates`. Original method bodies are scanned with balanced delimiters
and atomic strings/comments. Every statement must lower successfully before the
method becomes an artifact factory; unsupported dependencies block the method.

The operation IR includes local declarations/assignments and mutation destinations,
a bounded typed value AST, shell/IO operations and lexical scopes. `value_expressions.py` implements
Groovy truth, typed equality, lazy boolean/Elvis/ternary evaluation, literal
collections, property/index access, safe navigation and a whitelist of pure
operations. Arithmetic is bounded to integers (and explicit string/list/map
concatenation); Groovy decimal division/arithmetic stays unsupported rather than
using Python floating-point approximations. It never uses `eval`, invokes arbitrary source methods or reads host
state. Explicit list/map mutations affect data values only; unknown receivers and
custom setters are not granted arbitrary method dispatch. Assertions execute before enclosed
work. Source-known pure methods use this IR rather than sanitizer-driven rewriting.

Returned, assigned and ordinary calls share lexical resolution. Local methods and
parameters shadow Jenkins builtins; explicit script bridges retain DSL behavior.
Source wrappers bind named maps, positional/default arguments and known closures;
callee locals are renamed independently of captured caller variables. Callee and
closure returns do not return from the caller. Repeated/conditional closure calls
are supported when their control flow can be represented. Proven argument types
select unique overloads; ambiguous public overload entry points stay unresolved.
Immutable source-created receivers are accepted only when initialization and state
are proven; declared field types alone never justify dispatch. Arbitrary injected
objects, runtime constructor effects and escaping callbacks remain blockers.

Lexical declarations are removed at block exit, while writes to existing captures
are retained. Dataflow joins exclude terminating branches and reject missing
producers. Typed conditions remain in one Task when possible; graph predicates
produce explicit boolean results. Native `when` is reserved for equivalent string
parameter comparisons. Literal graph loops/maps expand within fixed limits;
runtime loops remain in one interpreter and cannot create a dynamic DAG.

`03_transformed/*.json` records the actual `lowered_operations` used for emission,
alongside classes, imports and top-level methods. Legacy expression and method
rewrites still run during emission. Simple final Python expressions preserve Groovy
implicit returns; locally declared calls are protected from Jenkins-step matching.

Runtime dataflow validates producers before consumers. Conditional-only producers,
unsupported values, or scopes that cannot preserve ordering become blockers instead
of undefined Python variables. Credentials retain all IDs, binding roles and variables;
images come from source pod templates or required image parameters. Source operation
IDs hash owner/signature and quote-aware token sequences, independent of formatting.
Wrapper expansion retains callee provenance and call-site IDs. Analysis collects
independent blockers with dependency chains without treating partial lowering as
converted code. Exact spans use original text; unavailable operation spans retain
explicitly labeled method fallbacks.

## Data operations and source-known builders

The original-source scanner separates indexed/property assignments from command
calls. Assignment destinations evaluate receiver and key once, before the right
hand side. Writes support maps and lists, including negative list indexes and
bounded list extension; direct writes to instance fields or Jenkins globals remain
blocked. List/map aliases survive assignments, wrapper arguments and closure
captures. `clone` is shallow; `add`, `addAll`, `put`, `putAll`, `remove`,
`removeAt`, `removeElement`, `clear` and `<<` have explicit data implementations.
Map `get(key, default)` inserts its default; `getOrDefault` does not.

Typed closure headers feed bounded `each`, `collect`, `findAll`, `collectEntries`,
`find`, `any` and `every` operations. Closure parameters/declarations remain local;
captured writes survive helper calls. Closure returns stop that invocation only.
Builders retain loop-local captures when returning branch closures. Collection
callbacks accept at most 1,000 entries, with a 10,000-operation executor budget.
Structural mutation operations on the collection being iterated fail explicitly,
including mutation through aliases and remove/add pairs with unchanged size.

`as` and `instanceof` support the modeled String, Map, List/Collection, Object,
Boolean, Integer and Number values, with erased generic collection arguments.
Unsupported custom coercions, Long/decimal type distinctions and arbitrary object
construction remain blockers. String operations include `toString`, `substring`
(UTF-16 bounds), literal `replace`, `tokenize`, `capitalize` and `split`. Split
supports literal delimiters and a deliberately restricted Java-compatible regex
subset; unsupported dynamic patterns fail explicitly instead of using Python regex
semantics. Existing trim/case/join operations remain available.

Nested helper/IO calls become explicit invocation expressions, so argument order,
safe navigation and lazy boolean/ternary arms remain intact. Source methods still
take precedence over same-named value methods. Data collection fields are resolved
before the injected-service guard; a service exposing a method named `get` does not
thereby become a map. Deferred expression failures are finalized per source
statement, preserving independent blocker records and their spans.

Computed environment lists execute at Task runtime. Credential descriptors and
parallel maps instead pass through `static_scopes.py`, which uses only source
constants and the bounded data interpreter. It never reads parameters, controller
state, files or environment values to select a graph or Secret binding. Helpers can
assemble finite maps using `collectEntries`, typed loops or indexed writes.
Unknown graph shape, runtime credential IDs, `failFast`, and builders mutating
external data stay blocked. Branch bodies can still consume declared runtime data.
These operation builders support scripted libraries. The separate Declarative
layer below reuses them for isolated bodies and bounded sequential lifecycles;
Job DSL stays unmapped.

## Declarative structural analysis

`transformer/declarative.py` recognizes unqualified pipeline closures in library
methods before ordinary operation lowering. A separate directive tree retains
arbitrary nesting, raw source, preamble/trailing statements, conditions and post
blocks. Unknown helpers and directives are preserved. Each stage has a structural
identity and an independent steps-body analysis; captured inputs must be supplied
explicitly. Source-known helper resolution and the existing operation IR are reused.
Stage/post bodies are not implicitly promoted to a runnable whole pipeline.
Native `script` closures use the existing scoped operation model, including when
nested inside supported wrappers. Their locals do not leak into adjacent blocks;
source-defined helpers named `script` retain lexical resolution precedence.

Parameter declarations retain type, description, defaults, choices and unresolved
expressions as metadata. Literal/static-final source initializers can be resolved
without evaluating Groovy or querying Jenkins. Unknown parameter extensions retain
their original source. Stage 3 JSON includes `declarative_pipelines` alongside
`lowered_operations`, using the same analysis even with intermediates disabled.

`source_receivers.py` proves typed local receiver identity using complete class
source, field-assignment constructors with source-known arguments, `this`/`super`
delegation and inherited fields/methods. Parent constructors precede child field
initializers. Final or explicitly private/protected fields require evidence of no
other writers; inherited name collisions, runtime initialization effects, ambiguous
constructors, rebinding, shadowing and object escape remain blockers. Source-known
map `+=` in a constructor preserves merge/rebinding semantics. Declared types alone
do not authorize dispatch, including when an injected field is interface-typed.
Implemented interfaces must be supplied as source-only signatures; unknown traits,
interface fields/implementations and annotations cannot silently contribute effects.

Pure single-expression getters and exact private-cache getters are supported. A
cache getter must test null (or source-object truth), assign one source constructor
and return that same cache, without extra effects or other writers. Accepted
constructors have no runtime effects; repeated reads preserve receiver identity.
Custom truth methods and general mutable caches stay blocked. No Groovy object is
instantiated or source code executed during conversion.

`factory_contracts.py` records constructor signatures/delegations and recognized
lazy getter targets/arguments even when a factory call has incompatible arguments.
These dependency records have `kind: factory_contract`, `status: inspection_only`;
they do not count as resolved or executable operations. Constructor blockers retain
candidate signatures and provided types. Resolved calls (including command syntax),
getters and constructor delegation are also recorded per Declarative entry point
in `dependencies`. This is partial source evidence, not arbitrary dynamic dispatch.

`declarative_execution.py` lowers the supported sequential subset into one shared
runtime: preamble values, guards, literal environments, sequential steps and ordered post
conditions. `execution` stores status, mode, plans, required inputs, requirements
and independent blockers. Source parameters remain unbound; Boolean strings are
decoded before the preamble and declared parameters are exported to the environment.
Full-flow validation rejects conditional-only producers and cleanup reads without
initialization. A stage body's isolated input requirements do not become invented
whole-pipeline inputs. Only source method arguments and instance captures can be
explicit whole-pipeline inputs. Unsupported directives are never dropped.

See [the migration plan](declarative/README.md) for implemented and remaining work.

## Downstream

Step 4 materializes Python source from the typed AST + these transformers.
