# Step 2 — Extract typed AST → `02_typed_ast/`

**Purpose:** Lift the CST into a **typed abstract syntax tree (AST)** that
names packages, imports, classes, interfaces, enums, fields, methods, and
top-level `vars/` callables — the structure later transformers and the emitter
consume.

**Primary code:**
- `GroovyParser.parse_file` / `parse_source` — `parser/groovy_ast.py`
- Node types — `parser/ast_nodes.py` (`GroovySourceFile`, `ClassDecl`, …)
- Fallback — `parser/fallback_parser.py` (regex recovery when tree-sitter fails)
- Dump helper — `Converter._source_file_to_dict`

**Output directory:** `02_typed_ast/` (`.json` summaries per input file)

## Acronyms for this stage

| Term | Meaning here |
|------|----------------|
| **AST** | Abstract Syntax Tree — language-level nodes (`class`, `method`, `import`), not every brace/token. |
| **CST** | Input shape from step 1; this stage *extracts* meaning from it (and may re-parse). |
| **POJO** | Simple field-heavy classes that step 3/4 will map toward `@dataclass`. |
| **CPS** / **@NonCPS** | Jenkins execution hint; recorded on methods when present and later stripped. |

## What it does

1. Parse the captured step-1 source via `GroovyParser.parse_source` (tree-sitter walk of
   top-level declarations; same pre-parse normalize as step 1).
2. Populate a `GroovySourceFile`:
   - `package`, `imports`
   - `classes` (`ClassDecl` / `InterfaceDecl` / `EnumDecl`)
   - `top_level_methods` (typical of `vars/*.groovy` `def call(...)`)
   - `parse_errors` (CST summaries, for the per-file JSON dump)
   - `used_fallback` / `fallback_details` when the regex fallback replaces or
     merges into the typed AST
3. If the CST has errors:
   - Run the **fallback regex parser**.
   - Prefer fallback classes when tree-sitter found none.
   - Merge missing fields/methods/extends/implements/constructors/**enum values**
     from fallback when tree-sitter produced a partial class.
   - For `vars/`-style files, adopt fallback top-level methods when needed.
4. Write a JSON view under `02_typed_ast/` (class names, field/method outlines,
   import list, `parse_errors`, fallback flags) for debugging — not a full
   round-trip of every statement body AST.

## Stage report vs step 1

`02_typed_ast/conversion_report.yaml` records **step-2-specific** events only:

- Fallback adoption (`Used fallback regex parser…` with structured `details`)
- Extraction / conversion exceptions attributed to this stage

CST `Parse error` / `Parse missing` lines are **not** re-listed here — they
already appear on `01_raw_ast/conversion_report.yaml` with full `details`.
They remain on the per-file `02_typed_ast/*.json` under `parse_errors`.

## Important behavioral notes

- Method **bodies** remain largely as raw Groovy text on `MethodDecl` nodes;
  deep statement rewriting happens in the method / Jenkins DSL transformers
  during emit (steps 3–4), not as a separate persisted full AST rewrite today.
- Soft failures on this stage (fallback notices) do **not** alone mark the file
  as overall `failed`.

## Original operation source

`parser/source_bodies.py` attaches `original_body_text`, `original_body_line`,
`original_body_column`, and `original_location` to methods using a quote/comment-aware scanner. Operation
lowering uses this original text so normalization cannot change shell quoting or
reported source lines. Missing untyped parameters are recovered from the existing
parameter parser; source-declared parameter types that CST extraction missed are
recovered from the matching original signature. These types support conservative
overload selection. If an original span cannot be established it stays unavailable;
generated Python line numbers are never substituted for source positions.

## Downstream

Step 3 records a transform summary; step 4’s emitter applies the transformers
to these typed nodes and produces Python source.

Conversion pins this same source text in `source-manifest.json`; step 2 does not
reread a potentially changing input file between parsing and fingerprinting.
Class nodes also retain `original_body_text` so source receiver analysis can reject
static/instance initializer blocks instead of silently dropping their effects.
A unique source constructor misread by the CST as a same-name method after an
uninitialized field is repaired only when the original declaration, parameter
count and body agree. Explicitly typed same-name methods are not constructors.
Receiver analysis separately checks source/parsed constructor completeness, so a
missing constructor cannot silently become an implicit default constructor.
