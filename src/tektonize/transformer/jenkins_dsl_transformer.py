"""Transform Jenkins DSL calls to Tekton task library equivalents.

Maps: script.sh() -> TaskStep(script=...), script.stage() -> task boundary,
withCredentials -> SecretRef, withEnv -> env dict, catchError -> on_error='continue',
echo -> print/logging. Unsupported steps -> TEKTONIZE-TODO markers.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from tektonize.markers import todo_comment


@dataclass
class JenkinsDSLCall:
    """A detected Jenkins DSL call."""

    step_name: str = ""
    arguments: str = ""
    has_closure: bool = False
    line: str = ""


@dataclass
class TektonMapping:
    """Result of mapping a Jenkins DSL call to Tekton."""

    python_code: str = ""
    todo_marker: str = ""
    secret_refs: list[str] = field(default_factory=list)
    is_stage_boundary: bool = False


# Jenkins steps -> Python/Tekton equivalents (used by detect_jenkins_calls + docs).
# Live emission for these often goes through dedicated handlers below.
STEP_MAPPINGS: dict[str, str] = {
    "sh": "TaskStep(script={args})",
    "echo": "print({args})",
    "error": "raise RuntimeError({args})",
    "sleep": '# TaskStep(script="sleep {args}")',
    "writeFile": "# TaskStep(script=write_file {args})",
    "readFile": "# read_file({args})",
    "readJSON": "json.loads({args})",
    "archiveArtifacts": "# TaskDefinition.results stub: archive_artifacts({args})",
    "junit": "# TaskDefinition.results stub: junit({args})",
    "cleanWs": "# WorkspaceRef cleanup: clean_workspace({args})",
    "checkout": "# TaskRef(task_ref='git-clone')",
    "unstash": "# WorkspaceRef stub: unstash({args})",
    "stash": "# WorkspaceRef stub: stash({args})",
}

# Jenkins / plugin steps that remain TEKTONIZE-TODO (category C / out of core).
# A/B steps (timeout, retry, withEnv, …) are handled by dedicated emitters below.
# Library-specific with*/sh* wrappers are structural — see ``_WRAPPER_OPENER_RE``.
TODO_STEPS: dict[str, str] = {
    "build": "script.build(job:) requires job-invoker converter to create separate PipelineRun",
    "slackSend": "slackSend -> Tekton finally task or notification mechanism",
    "input": "input step -> manual approval task (Tekton CustomRun or Pipeline approval gate)",
    "emailext": "emailext -> notification task",
    "lock": "lock -> Tekton concurrency controls",
    "milestone": "milestone -> Tekton Pipeline ordering",
    "properties": "properties() -> Tekton PipelineRun params/triggers",
    "withVault": "withVault() -> map to Tekton Vault sidecar or External Secrets Operator",
    "wrap": "wrap([$class: 'BuildUser']) -> no equivalent; user info from trigger context",
    "addInfoBadge": "addInfoBadge -> no equivalent; use Tekton task result annotations",
    "removeBadges": "removeBadges -> no equivalent",
    "reportResults": "reportResults -> custom Tekton task for results upload",
    "stepReportResults": "stepReportResults -> custom Tekton task for results upload",
}

# Unit suffixes Jenkins timeout() accepts → Tekton duration suffix.
_TIMEOUT_UNITS: dict[str, str] = {
    "NANOSECONDS": "ns",
    "MICROSECONDS": "us",
    "MILLISECONDS": "ms",
    "SECONDS": "s",
    "MINUTES": "m",
    "HOURS": "h",
    "DAYS": "d",
}


class JenkinsDSLTransformer:
    """Transform Jenkins DSL calls in method bodies to Tekton equivalents."""

    # Optional ``self.script.`` / ``script.`` / bare step prefix.
    _SCRIPT_PREFIX = r"(?:self\.)?(?:script\.)?"

    # CPS-style wrappers: ``(self.|this.|steps.foo.)?(with\w+|sh\w+)(…) {``.
    # ``sh\w+`` requires chars after ``sh`` so bare Jenkins ``sh`` is excluded.
    # ``withCredentials`` / ``withEnv`` are handled specially before this runs.
    _WRAPPER_OPENER_RE = re.compile(
        r"^(?:(?:self|this)\.)?(?:(?:\w+\.)*)?"
        r"(?P<name>with\w+|sh\w+)\b"
        r".*?"
        r"(?:\(\s*\{\s*$|\(\s*\[\s*$|\{\s*$|\[\s*$|\(\s*$)"
    )

    # Core Jenkins steps that must not use the generic wrapper path.
    _WRAPPER_SPECIAL = frozenset({"withCredentials", "withEnv"})

    # ``self.script.junit`` / ``archiveArtifacts`` / … → TODO (consume, not GROOVY).
    _SCRIPT_TODO_STEPS = frozenset(
        {
            "junit",
            "archiveArtifacts",
            "writeYaml",
            "writeFile",
            "readFile",
            "readJSON",
            "readYaml",
            "writeJSON",
            "fileExists",
            "checkout",
            "unstash",
            "stash",
            "cleanWs",
            "usernamePassword",
            "sshagent",
            "string",
            "file",
            # Job DSL helpers often wrapped as ``return script.choice(…)``.
            "buildDiscarder",
            "logRotator",
            "parameters",
            "booleanParam",
            "choice",
            "text",
            "pipelineTriggers",
            "cron",
            "parameterizedCron",
            "disableConcurrentBuilds",
        }
    )

    _JOB_DSL_SCRIPT_RE = re.compile(
        r"^(?:return\s+)?(?:(?:self|context)\.)?script\.(?:"
        r"buildDiscarder|logRotator|parameters|booleanParam|choice|text|"
        r"pipelineTriggers|cron|parameterizedCron|disableConcurrentBuilds|"
        r"writeJSON"
        r")\s*\("
    )

    # IO / credential / artifact helpers — whole line → TODO even mid-expression.
    _SCRIPT_IO_CRED_RE = re.compile(
        r"\b(?:self\.)?script\.(?:"
        r"fileExists|readYaml|readFile|writeYaml|writeFile|readJSON|"
        r"string|usernamePassword|file|sshagent|"
        r"archiveArtifacts|junit|checkout|unstash|stash|cleanWs"
        r")\s*\("
    )

    # Shell / ansible command lines (line-start only — not string mentions).
    _SHELL_CMD_RE = re.compile(
        r"^(?:"
        r"ansible-[\w-]+|ansible\s|"
        r"source\s|sshagent\s*\(|"
        r"[\w.-]+\s+ansible_user="
        r")"
    )

    def __init__(self, dsl_hints: dict[str, str] | None = None) -> None:
        # When set, consuming lines of a multiline ``sh """…"""`` body.
        self._sh_quote: str | None = None
        # Held ``exitCode = script.sh(`` line awaiting ``script: """``.
        self._sh_held_opener: str | None = None
        # After closing ``"""``, consume trailing kwargs / ``)``.
        self._sh_trailer: bool = False
        # Consuming map-arg tails after ``withX({`` → TODO.
        self._with_map_todo: bool = False
        # Absorb leaked shell timing bodies (START=/END=) outside TaskStep.
        self._shell_leak_todo: bool = False
        # Job DSL / Declarative / GitSCM block absorb (brace depth).
        self._block_todo_depth: int = 0
        # Job DSL ``description = '''…'''`` body absorb.
        self._desc_quote: str | None = None
        # After with*/sh* + ``"""`` body, absorb the trailing closure ``}``.
        self._expect_wrapper_close: bool = False
        # Prior emit was TaskStep / with* TODO / ``# |`` — shell cmds become ``# |``.
        self._shell_body_ctx: bool = False
        # Explicit flag: last emit was a structural with*/sh* wrapper TODO.
        self._after_wrapper_todo: bool = False
        # Optional stepName -> TODO message overlays (wording only).
        self._dsl_hints: dict[str, str] = dict(dsl_hints or {})

    def transform_body(self, body_text: str) -> str:
        """Transform all Jenkins DSL calls in a method body."""
        self._sh_quote = None
        self._sh_held_opener = None
        self._sh_trailer = False
        self._with_map_todo = False
        self._shell_leak_todo = False
        self._block_todo_depth = 0
        self._desc_quote = None
        self._expect_wrapper_close = False
        self._shell_body_ctx = False
        self._after_wrapper_todo = False
        lines = body_text.split("\n")
        result_lines: list[str] = []

        for line in lines:
            for transformed in self._transform_line(line):
                result_lines.append(transformed)
                self._nudge_shell_body_ctx(transformed)

        # Flush a held opener that never saw ``script: """``.
        if self._sh_held_opener is not None:
            for transformed in self._emit_held_opener_as_normal():
                result_lines.append(transformed)
            self._sh_held_opener = None

        return "\n".join(result_lines)

    def _emit_held_opener_as_normal(self) -> list[str]:
        """Re-process a held ``sh(`` line without holding it again."""
        held = self._sh_held_opener
        self._sh_held_opener = None
        if held is None:
            return []
        return self._transform_line_inner(held, allow_hold=False)

    def _transform_line(self, line: str) -> list[str]:
        """Transform a line; may flush a previously held ``sh(`` opener first."""
        stripped = line.strip()

        # Held opener + ``script: """`` → drop opener, start TaskStep.
        if self._sh_held_opener is not None:
            if re.match(
                r"^script\s*[:=]\s*(\"\"\"|\'\'\')\s*$", stripped
            ) and not stripped.startswith(("//", "#")):
                self._sh_held_opener = None
                return self._transform_line_inner(line, allow_hold=False)
            # Not a named script opener — emit held, then this line.
            held = self._sh_held_opener
            self._sh_held_opener = None
            out = self._transform_line_inner(held, allow_hold=False)
            out.extend(self._transform_line_inner(line, allow_hold=True))
            return out

        return self._transform_line_inner(line, allow_hold=True)

    def _transform_line_inner(self, line: str, *, allow_hold: bool) -> list[str]:
        """Transform a single line containing potential Jenkins DSL calls."""
        stripped = line.strip()
        indent = self._get_indent(line)

        # Job DSL multiline description body.
        if self._desc_quote is not None:
            if not stripped:
                return []
            if self._desc_quote in stripped:
                self._desc_quote = None
            return [
                todo_comment(
                    "Job DSL description continuation (not converted)",
                    indent=indent,
                )
            ]

        # Job DSL / Declarative / GitSCM block body → TODO (consume nested lines).
        if self._block_todo_depth > 0:
            if not stripped:
                return []
            self._block_todo_depth += stripped.count("{") - stripped.count("}")
            if self._block_todo_depth < 0:
                self._block_todo_depth = 0
            return [
                todo_comment(
                    "Job DSL / Declarative / GitSCM block continuation",
                    indent=indent,
                )
            ]

        # Continue a multiline sh / GString body as TaskStep comment lines
        # (must run before shell-leak detection so START=/END= stay in the body).
        if self._sh_quote is not None:
            if self._sh_quote in stripped:
                self._sh_quote = None
                self._sh_trailer = True
                return [f"{indent}# TaskStep(... {stripped})"]
            if not stripped or stripped.startswith("//") or stripped.startswith("#"):
                if stripped.startswith("//"):
                    return [indent + stripped.replace("//", "#", 1)]
                return [line]
            return [f"{indent}# | {stripped}"]

        # Leaked shell timing / arithmetic outside an open TaskStep.
        if self._shell_leak_todo:
            if not stripped:
                return []
            if (
                re.match(
                    r"^(START|END|SECONDS)=",
                    stripped,
                )
                or "print($((" in stripped
                or stripped.startswith("echo $((")
                or re.match(r"^#\s*\|", stripped)
                or stripped in ('"""', "'''", '""")', "''')")
            ):
                if stripped in ('"""', "'''", '""")', "''')"):
                    self._shell_leak_todo = False
                return [f"{indent}# | {stripped}"]
            self._shell_leak_todo = False
            # Fall through.

        if re.match(
            r"^(?:(?:START|END)=\\?\$\(date|SECONDS=|print\(\\?\$\(\(|echo\s+\\?\$\(\()",
            stripped,
        ) and not stripped.startswith(("//", "#")):
            self._shell_leak_todo = True
            return [f"{indent}# | {stripped}"]

        # ansible-playbook / source / sshagent / inventory host lines.
        if self._SHELL_CMD_RE.match(stripped) and not stripped.startswith(("//", "#")):
            if stripped.rstrip().endswith("{") or ") {" in stripped:
                depth = stripped.count("{") - stripped.count("}")
                if depth > 0:
                    self._block_todo_depth = depth
            # Prefer ``# |`` (TaskStep script fragment) over orphan TODO.
            return [f"{indent}# | {stripped}"]

        # Map-arg tails after ``withFailureNotification({`` / ``([`` TODO opener.
        if self._with_map_todo:
            if not stripped:
                return []
            # Entry lines, closers ``}) {`` / ``})`` / ``] ) {``, nested debris.
            if (
                re.match(r"^(['\"]).*\1\s*:", stripped)
                or re.match(r"^[\w.]+\s*:", stripped)
                or re.match(r"^\}?\s*\)\s*\{?\s*$", stripped)
                or re.match(r"^\]\s*\)\s*\{?\s*$", stripped)
                or stripped in ("})", "}) {", "])", "]) {", "},", "}")
                or stripped.startswith("#")
            ):
                done = bool(
                    re.match(r"^\}?\s*\)\s*\{?\s*$", stripped)
                    or re.match(r"^\]\s*\)\s*\{?\s*$", stripped)
                    or stripped in ("})", "}) {", "])", "]) {")
                )
                if done:
                    self._with_map_todo = False
                return [
                    todo_comment(
                        "with* map-arg continuation -> part of prior with* TODO",
                        indent=indent,
                    )
                ]
            self._with_map_todo = False
            # Triple-quoted shell body right after with*/sh* wrapper opener.
            if stripped in ('"""', "'''") or re.match(r"^(\"\"\"|\'\'\')\s*$", stripped):
                self._sh_quote = stripped[:3]
                self._expect_wrapper_close = True
                return [f"{indent}# TaskStep(script={self._sh_quote}"]
            # Fall through — body of the with* closure.

        # Complete ``withX(args) {`` / ``shY(…) {`` then bare ``"""`` → TaskStep.
        if self._after_wrapper_todo and (
            stripped in ('"""', "'''") or re.match(r"^(\"\"\"|\'\'\')\s*$", stripped)
        ):
            self._sh_quote = stripped[:3]
            self._expect_wrapper_close = True
            return [f"{indent}# TaskStep(script={self._sh_quote}"]

        if self._expect_wrapper_close and stripped in ("}", "})", "}) {"):
            self._expect_wrapper_close = False
            return [
                todo_comment(
                    "with*/sh* closure closer -> absorbed into prior wrapper TODO",
                    indent=indent,
                )
            ]

        # Trailing kwargs / closer after a named-arg multiline sh body.
        if self._sh_trailer:
            if not stripped:
                return []
            if re.match(r"^[A-Za-z_]\w*\s*=", stripped) or re.match(r"^\)\s*,?\s*$", stripped):
                if re.match(r"^\)\s*,?\s*$", stripped):
                    self._sh_trailer = False
                return [f"{indent}# TaskStep(... {stripped})"]
            self._sh_trailer = False
            # Fall through and re-process this line.

        sp = self._SCRIPT_PREFIX

        # Named-arg multiline: self.script.sh(script: """  / sh(script: '''
        # Also ``def exitCode = script.sh(script: """`` after span-join.
        m = re.match(
            rf"^(?:(?:def|String|int|Integer|Object|var)\s+)?"
            rf"(?:\w+\s*=\s*)?{sp}sh\b\s*\(\s*script\s*[:=]\s*(\"\"\"|\'\'\')\s*$",
            stripped,
        )
        if m and not stripped.startswith(("//", "#")):
            self._sh_quote = m.group(1)
            return [f"{indent}# TaskStep(script={m.group(1)}"]

        # Also: script.sh(\n    script: """  (after named-arg rewrite: script=""")
        m = re.match(r"^script\s*[:=]\s*(\"\"\"|\'\'\')\s*$", stripped)
        if m and not stripped.startswith(("//", "#")):
            self._sh_quote = m.group(1)
            return [f"{indent}# TaskStep(script={m.group(1)}"]

        # ``exitCode = self.script.sh(`` / ``script.sh(`` — hold until script: """
        if (
            allow_hold
            and not stripped.startswith(("//", "#"))
            and re.search(r"(?:self\.)?(?:script\.)?sh\b\s*\(\s*$", stripped)
            and '"""' not in stripped
            and "'''" not in stripped
        ):
            self._sh_held_opener = line
            return []

        # Multiline opener: sh """ / self.script.sh("""
        m = re.match(
            rf"^(?:\w+\s*=\s*)?{sp}sh\b\s*\(?\s*(\"\"\"|\'\'\')\s*\)?\s*$",
            stripped,
        )
        if m and not stripped.startswith("//") and not stripped.startswith("#"):
            self._sh_quote = m.group(1)
            return [f"{indent}# TaskStep(script={m.group(1)}"]

        # self.script.sh(...) / script.sh(...) -> TaskStep (single-line)
        m = re.match(
            rf"^(?:\w+\s*=\s*)?{sp}sh\b\s*\(?\s*(.+?)\s*\)?\s*$",
            stripped,
        )
        if m and not stripped.startswith("//") and not stripped.startswith("#"):
            args = m.group(1)
            # Do not treat a bare opener quote as a complete single-line sh.
            if args in ('"""', "'''"):
                self._sh_quote = args
                return [f"{indent}# TaskStep(script={args}"]
            # Named script: """ opener glued on one line with trailing junk
            m_named = re.match(r"script\s*[:=]\s*(\"\"\"|\'\'\')\s*$", args)
            if m_named:
                self._sh_quote = m_named.group(1)
                return [f"{indent}# TaskStep(script={m_named.group(1)}"]
            return [f"{indent}# TaskStep(script={args})"]

        # (context.|self.)?script.echo(...) / echo(...) -> print(...)
        m = re.match(
            rf"^(?:(?:self|context)\.)?{sp}echo\s*\(?(.+?)\)?\s*$",
            stripped,
        )
        if m and not stripped.startswith("//") and not stripped.startswith("#"):
            return [f"{indent}print({m.group(1)})"]

        # script.params.FOO / context.script.params['X'] → params… (names only)
        if re.search(
            r"\b(?:(?:self|context)\.)?script\.params\b", stripped
        ) and not stripped.startswith(("//", "#")):
            rewritten = re.sub(
                r"\b(?:(?:self|context)\.)?script\.params\b",
                "params",
                stripped,
            )
            return [f"{indent}{rewritten}"]

        # Job DSL: return script.choice(...) / script.buildDiscarder(...) → TODO
        if self._JOB_DSL_SCRIPT_RE.match(stripped) and not stripped.startswith(("//", "#")):
            step_m = re.search(r"script\.(\w+)\s*\(", stripped)
            step = step_m.group(1) if step_m else "jobDsl"
            if stripped.rstrip().endswith("{") or ") {" in stripped:
                depth = stripped.count("{") - stripped.count("}")
                if depth > 0:
                    self._block_todo_depth = depth
            return [
                todo_comment(
                    f"script.{step} -> Job DSL / Tekton param (not converted)",
                    indent=indent,
                )
            ]

        # ``def createInstanceOutput = script.sh( script="""`` (named-arg megline)
        # Allow ``def`` / typed decl prefixes left by span-join before type strip.
        _sh_assign = (
            r"^(?:(?:def|String|int|Integer|Object|var)\s+)?"
            r"(?:\w+\s*=\s*)?(?:(?:self|context)\.)?(?:script\.)?sh\b\s*\(\s*"
            r"script\s*=\s*(\"\"\"|\'\'\')"
        )
        m = re.match(_sh_assign + r"\s*$", stripped)
        if m and not stripped.startswith(("//", "#")):
            self._sh_quote = m.group(1)
            return [f"{indent}# TaskStep(script={m.group(1)}"]
        m = re.match(_sh_assign, stripped)
        if m and not stripped.startswith(("//", "#")):
            self._sh_quote = m.group(1)
            # If the opener megline continues past the quote, absorb as TODO.
            if not re.search(r"(\"\"\"|\'\'\')\s*$", stripped):
                return [
                    todo_comment(
                        "script.sh named-arg megline -> TaskStep",
                        indent=indent,
                    )
                ]
            return [f"{indent}# TaskStep(script={m.group(1)}"]

        # self.script.error(...) / script.error(...) -> raise
        m = re.match(rf"^{sp}error\s*\((.+?)\)\s*$", stripped)
        if m:
            return [f"{indent}raise RuntimeError({m.group(1)})"]

        # self.script.stage(...) / script.stage(...) / builder.stage(...) {
        m = re.match(
            r"^(?:self\.script\.|script\.|(?:\w+\.)?)?stage\s*\((.+)\)\s*\{?\s*$",
            stripped,
        )
        if m and not stripped.startswith(("//", "#")):
            label = m.group(1).strip().strip("'\"")
            return [f"{indent}# --- Stage: {label} ---"]

        # Mid-line IO / credential helpers → structured emit (not GROOVY).
        if self._SCRIPT_IO_CRED_RE.search(stripped) and not stripped.startswith(("//", "#")):
            step_m = re.search(
                r"\b(?:self\.)?script\.(\w+)\s*\(",
                stripped,
            )
            step = step_m.group(1) if step_m else "binding"
            # Absorb trailing closure bodies (sshagent { … }).
            if stripped.rstrip().endswith("{") or ") {" in stripped:
                depth = stripped.count("{") - stripped.count("}")
                if depth > 0:
                    self._block_todo_depth = depth
            mapped = self._emit_script_io_step(step, stripped, indent)
            if mapped is not None:
                return mapped
            return [
                todo_comment(
                    f"script.{step} -> Tekton credentials / workspace step",
                    indent=indent,
                )
            ]

        # Megline setup: ``(def )?script = context.script def steps = …`` (+ optional stage)
        if (
            re.match(r"^(?:def\s+)?script\s*=\s*context\.script\b", stripped)
            and (
                " def " in f" {stripped} "
                or re.search(r"\b(?:self\.)?script\.stage\s*\(", stripped)
                or " if " in f" {stripped} "
            )
            and not stripped.startswith(("//", "#"))
        ):
            depth = stripped.count("{") - stripped.count("}")
            if depth > 0:
                self._block_todo_depth = depth
            # Prefer stage boundary when a literal stage name is present.
            stage_m = re.search(
                r"\b(?:self\.)?script\.stage\s*\(\s*(['\"])([^'\"]+)\1",
                stripped,
            )
            if stage_m:
                return [f"{indent}# --- Stage: {stage_m.group(2)} ---"]
            return [
                todo_comment(
                    "script=context.script megline -> Tekton stage sequence",
                    indent=indent,
                )
            ]

        # Map-held stage: ``stages[name] = { script.stage(…) {``
        if (
            re.search(r"\b(?:self\.)?script\.stage\s*\(", stripped)
            and not re.match(r"^(?:self\.)?script\.stage\s*\(", stripped)
            and not stripped.startswith(("//", "#"))
        ):
            depth = stripped.count("{") - stripped.count("}")
            if depth > 0:
                self._block_todo_depth = depth
            stage_m = re.search(
                r"\b(?:self\.)?script\.stage\s*\(\s*(['\"])([^'\"]+)\1",
                stripped,
            )
            if stage_m:
                return [f"{indent}# --- Stage: {stage_m.group(2)} ---"]
            # Non-literal stage arg — still mark a stage boundary stub.
            return [f"{indent}# --- Stage: (embedded) ---"]

        # self.script.junit / archiveArtifacts / writeYaml / checkout → structured emit
        m = re.match(
            rf"^{sp}(\w+)\s*\(",
            stripped,
        )
        if (
            m
            and m.group(1) in self._SCRIPT_TODO_STEPS
            and not stripped.startswith(("//", "#"))
            and (stripped.startswith("self.script.") or stripped.startswith("script."))
        ):
            step = m.group(1)
            mapped = self._emit_script_io_step(step, stripped, indent)
            if mapped is not None:
                return mapped
            return [
                todo_comment(
                    f"script.{step} -> Tekton task result / workspace step",
                    indent=indent,
                )
            ]

        # script.dir(...) { -> working_dir=
        dir_m = re.search(
            r"(?:^|\.)dir\s*\(\s*(.+?)\s*\)\s*\{?\s*$",
            stripped,
        )
        if dir_m and (
            stripped.rstrip().endswith("{") or ") {" in stripped or stripped.rstrip().endswith(")")
        ):
            path = dir_m.group(1).strip()
            self._mark_wrapper_context(stripped)
            return [f"{indent}# working_dir={path}"]

        # Job DSL / Declarative top-level blocks — absorb nested body as TODO.
        if re.match(
            r"^(?:pipeline|namespaces|cleanup|failure|success|aborted|unstable)\s*\{\s*$",
            stripped,
        ):
            self._block_todo_depth = 1
            return [
                todo_comment(
                    "Job DSL / Declarative block -> Tekton task/pipeline structure "
                    "(not converted)",
                    indent=indent,
                )
            ]

        # Declarative sections — absorb until brace depth returns to 0.
        # Also meglines: ``stages { stage('X') { …`` (content after opener).
        m_decl = re.match(
            r"^(?:script|steps|always|post|stages|agent|options|parameters|"
            r"environment|when|node)\s*\{",
            stripped,
        )
        if m_decl and not stripped.startswith(("//", "#")):
            depth = stripped.count("{") - stripped.count("}")
            if depth > 0:
                self._block_todo_depth = depth
            return [
                todo_comment(
                    "declarative/script block -> Tekton task/pipeline structure " "(not converted)",
                    indent=indent,
                )
            ]

        # GitSCM / checkout scm: [ $class: 'GitSCM', … ]
        if (
            re.search(r"\$class\s*:\s*'GitSCM'", stripped)
            or re.search(r"\bcheckout\s+scm\s*:", stripped)
            or (
                "userRemoteConfigs" in stripped
                and (stripped.rstrip().endswith("{") or stripped.rstrip().endswith("["))
            )
        ) and not stripped.startswith(("//", "#")):
            if stripped.rstrip().endswith(("{", "[")):
                self._block_todo_depth = 1
            url_m = re.search(
                r"""(?:url|URL)\s*:\s*['"]([^'"]+)['"]""",
                stripped,
            )
            branch_m = re.search(
                r"""(?:branches|branch).*?['"]([^'"]+)['"]""",
                stripped,
            )
            params: list[str] = []
            if url_m:
                params.append(f"'url': '{url_m.group(1)}'")
            if branch_m:
                params.append(f"'revision': '{branch_m.group(1)}'")
            if params:
                return [f"{indent}# TaskRef(task_ref='git-clone', params={{{', '.join(params)}}})"]
            return [f"{indent}# TaskRef(task_ref='git-clone')"]

        # Job DSL multiline description = '''…'''
        m_desc = re.match(r"^description\s*=\s*('''|\"\"\")(.*)$", stripped)
        if m_desc and not stripped.startswith(("//", "#")):
            quote = m_desc.group(1)
            rest = m_desc.group(2)
            if quote not in rest:
                self._desc_quote = quote
            return [
                todo_comment(
                    "Job DSL description -> pipeline annotation (not converted)",
                    indent=indent,
                )
            ]

        # stagesClosure={ ... } passed to a pipeline builder
        if re.search(r"\bstagesClosure\s*=\s*\{", stripped):
            return [f"{indent}# PipelineFragment task sequence:"]

        # Leftover ``}) {`` after withFailureNotification({…}) {
        if re.match(r"^\)\}\s*\{\s*$", stripped) or stripped == "}) {":
            return [
                todo_comment(
                    "map-arg closure closer -> absorbed into prior with* TODO",
                    indent=indent,
                )
            ]

        # withCredentials([...]) { -> SecretRef stub (secretName left blank)
        if "withCredentials" in stripped:
            self._mark_wrapper_context(stripped)
            return self._emit_with_credentials(stripped, indent)

        # withEnv([...]) { -> env dict
        if "withEnv" in stripped:
            self._mark_wrapper_context(stripped)
            return self._emit_with_env(stripped, indent)

        # catchError / warnError -> on_error='continue'
        if "catchError" in stripped or "warnError" in stripped:
            return [f"{indent}# on_error='continue'"]

        # timeout(time: N, unit: '…') { -> # timeout='…'
        timeout_emit = self._emit_timeout(stripped, indent)
        if timeout_emit is not None:
            return timeout_emit

        # retry(N) { -> # retries=N
        retry_emit = self._emit_retry(stripped, indent)
        if retry_emit is not None:
            return retry_emit

        # parallel(...) { / parallel([…]) -> sibling TaskRefs stub
        if re.search(r"\bparallel\b", stripped) and not stripped.startswith(("//", "#")):
            self._mark_wrapper_context(stripped)
            return [f"{indent}# PipelineFragment parallel: sibling TaskRefs"]

        # container('image') { -> TaskStep.image
        cont_m = re.search(
            r"\bcontainer\s*\(\s*(['\"])([^'\"]+)\1",
            stripped,
        )
        if cont_m and not stripped.startswith(("//", "#")):
            self._mark_wrapper_context(stripped)
            return [f"{indent}# TaskStep.image={cont_m.group(1)}{cont_m.group(2)}{cont_m.group(1)}"]

        # node(...) { -> Tekton schedules pods by default (skip Declarative ``node {``).
        if (
            re.search(r"\bnode\s*[\(\{]", stripped)
            and not stripped.startswith(("//", "#"))
            and not re.match(r"^node\s*\{", stripped)
        ):
            self._mark_wrapper_context(stripped)
            return [
                f"{indent}# (Tekton schedules on any available pod; " f"node label not applied)"
            ]

        # podTemplate → best-effort image extract
        if re.search(r"\bpodTemplate\b", stripped) and not stripped.startswith(("//", "#")):
            self._mark_wrapper_context(stripped)
            img_m = re.search(
                r"""(?:image|name)\s*:\s*['"]([^'"]+)['"]""",
                stripped,
            )
            if img_m:
                return [
                    f"{indent}# TaskStep.image='{img_m.group(1)}' "
                    f"(from podTemplate; full pod template not converted)"
                ]
            return [
                f"{indent}# TaskStep.image=(from podTemplate; " f"full pod template not converted)"
            ]

        # httpRequest → curl TaskStep stub
        if re.search(r"\bhttpRequest\b", stripped) and not stripped.startswith(("//", "#")):
            return self._emit_http_request(stripped, indent)

        # libraryResource → ConfigMap / workspace stub
        if re.search(r"\blibraryResource\b", stripped) and not stripped.startswith(("//", "#")):
            return [
                f"{indent}# WorkspaceRef/ConfigMap stub: libraryResource "
                f"(choose binding manually)"
            ]

        # sleep(N) / sleep(time: N, unit: …)
        sleep_emit = self._emit_sleep(stripped, indent)
        if sleep_emit is not None:
            return sleep_emit

        # ansiColor / timestamps — no Tekton equivalent (drop TEKTONIZE-TODO)
        if re.search(r"\bansiColor\b", stripped) and not stripped.startswith(("//", "#")):
            self._mark_wrapper_context(stripped)
            return [f"{indent}# ansiColor: no Tekton equivalent needed"]
        if re.search(r"\btimestamps\b", stripped) and not stripped.startswith(("//", "#")):
            self._mark_wrapper_context(stripped)
            return [f"{indent}# timestamps: Tekton logs include timestamps natively"]

        # stageWrapper('Name') { -> stage boundary when literal
        sw_m = re.search(
            r"\bstageWrapper\s*\(\s*(['\"])([^'\"]+)\1",
            stripped,
        )
        if sw_m and not stripped.startswith(("//", "#")):
            self._mark_wrapper_context(stripped)
            return [f"{indent}# --- Stage: {sw_m.group(2)} ---"]
        if re.search(r"\bstageWrapper\b", stripped) and not stripped.startswith(("//", "#")):
            self._mark_wrapper_context(stripped)
            return [f"{indent}# --- Stage: (stageWrapper) ---"]

        # Structural with*/sh* wrappers (any library) — early TODO + shell/map ctx.
        # Notification-style wrappers also get a finally stub hint.
        wrapper = self._match_wrapper_opener(stripped)
        if wrapper is not None:
            name = wrapper
            self._mark_wrapper_context(stripped)
            if self._looks_like_finally_wrapper(name):
                hint = self._dsl_hints.get(
                    name,
                    f"{name} -> PipelineFragment.finally_tasks stub",
                )
                return [
                    todo_comment(hint, indent=indent),
                    f"{indent}# PipelineFragment.finally_tasks: []  "
                    f"# bind notification/cleanup tasks manually",
                ]
            todo_msg = self._dsl_hints.get(
                name,
                f"{name} -> Tekton wrapper / credentials / env / task boundary",
            )
            return [todo_comment(todo_msg, indent=indent)]

        # Exact-name Jenkins / plugin steps that stay category-C TODOs.
        # Match real calls only — never words inside strings, comments, map
        # keys, property access, or ordinary identifiers that merely contain
        # a step name (e.g. config.get('path', 'input/config.yml')).
        for step, todo_msg in TODO_STEPS.items():
            if is_jenkins_step_call(stripped, step):
                if step.startswith(("with", "sh")) or step.endswith("Wrapper"):
                    self._mark_wrapper_context(stripped)
                msg = self._dsl_hints.get(step, todo_msg)
                return [todo_comment(msg, indent=indent)]

        # Remaining script.* / self.script.* / context.script.* / return script.*
        if re.match(
            r"^(?:return\s+)?(?:(?:self|context)\.)?script\.", stripped
        ) and not stripped.startswith(("//", "#")):
            if stripped.rstrip().endswith("{") or ") {" in stripped:
                depth = stripped.count("{") - stripped.count("}")
                if depth > 0:
                    self._block_todo_depth = depth
            return [
                todo_comment(
                    "script.* Jenkins binding -> Tekton context/env",
                    indent=indent,
                )
            ]

        return [line]

    def _match_wrapper_opener(self, stripped: str) -> str | None:
        """Return with*/sh* wrapper name when ``stripped`` is a closure opener."""
        if stripped.startswith(("//", "#")):
            return None
        m = self._WRAPPER_OPENER_RE.match(stripped)
        if not m:
            return None
        name = m.group("name")
        if name in self._WRAPPER_SPECIAL:
            return None
        return name

    @staticmethod
    def _looks_like_finally_wrapper(name: str) -> bool:
        """Heuristic: notification / failure wrappers map to finally_tasks stubs."""
        lower = name.lower()
        return any(
            token in lower
            for token in (
                "failurenotification",
                "notification",
                "notify",
                "finally",
                "cleanup",
            )
        )

    def _mark_wrapper_context(self, stripped: str) -> None:
        """Enable shell-body context; map-tail absorb only for open map-arg forms."""
        self._after_wrapper_todo = True
        # Multiline map-arg openers only (line ends mid-map). Complete
        # ``withX(args) {`` / ``withX(a, [k: v]) {`` must not set this.
        if (
            re.search(r"\(\s*\{\s*$", stripped)
            or re.search(r"\(\s*\[\s*$", stripped)
            or re.search(r"[\(\[]\s*$", stripped)
        ):
            self._with_map_todo = True

    def _get_indent(self, line: str) -> str:
        return line[: len(line) - len(line.lstrip())]

    def _emit_with_env(self, stripped: str, indent: str) -> list[str]:
        """Parse ``withEnv(['K=V', …])`` into ``# TaskStep.env |= {…}``."""
        pairs: list[str] = []
        for m in re.finditer(
            r"""['"]([A-Za-z_][\w]*)=([^'"]*)['"]""",
            stripped,
        ):
            key, val = m.group(1), m.group(2)
            pairs.append(f"'{key}': '{val}'")
        if pairs:
            return [f"{indent}# TaskStep.env |= {{{', '.join(pairs)}}}"]
        # Non-literal / empty — still emit the field hook.
        return [f"{indent}# TaskStep.env |= {{}}  # parse withEnv bindings manually"]

    def _emit_with_credentials(self, stripped: str, indent: str) -> list[str]:
        """Parse credential bindings into SecretRef stubs (secretName blank)."""
        keys: list[str] = []
        cred_id = ""
        id_m = re.search(
            r"""credentialsId\s*:\s*['"]([^'"]+)['"]""",
            stripped,
        )
        if id_m:
            cred_id = id_m.group(1)
        for pat in (
            r"""usernameVariable\s*:\s*['"]([^'"]+)['"]""",
            r"""passwordVariable\s*:\s*['"]([^'"]+)['"]""",
            r"""variable\s*:\s*['"]([^'"]+)['"]""",
            r"""keyFileVariable\s*:\s*['"]([^'"]+)['"]""",
        ):
            for m in re.finditer(pat, stripped):
                keys.append(m.group(1))
        # Deduplicate while preserving order.
        seen: set[str] = set()
        ordered: list[str] = []
        for k in keys:
            if k not in seen:
                seen.add(k)
                ordered.append(k)
        keys_repr = "[" + ", ".join(f"'{k}'" for k in ordered) + "]"
        id_note = (
            f"  # credentialsId={cred_id!r} (bind K8s secretName manually)"
            if cred_id
            else "  # bind K8s secretName manually"
        )
        return [
            f"{indent}# SecretRef(secret_name='', keys={keys_repr}){id_note}",
            f"{indent}# TaskStep.env_from_secrets={keys_repr}",
        ]

    def _emit_timeout(self, stripped: str, indent: str) -> list[str] | None:
        """``timeout(time: N, unit: 'MINUTES')`` → ``# timeout='Nm'``."""
        if not re.search(r"\btimeout\s*\(", stripped) or stripped.startswith(("//", "#")):
            return None
        time_m = re.search(
            r"""(?:time\s*[:=]\s*)?(\d+)\b""",
            stripped,
        )
        unit_m = re.search(
            r"""unit\s*[:=]\s*['"](\w+)['"]""",
            stripped,
            re.IGNORECASE,
        )
        if not time_m:
            self._mark_wrapper_context(stripped)
            return [f"{indent}# timeout=''  # set Tekton task/step timeout manually"]
        amount = time_m.group(1)
        unit_raw = (unit_m.group(1) if unit_m else "MINUTES").upper()
        suffix = _TIMEOUT_UNITS.get(unit_raw, "m")
        self._mark_wrapper_context(stripped)
        return [f"{indent}# timeout='{amount}{suffix}'"]

    def _emit_retry(self, stripped: str, indent: str) -> list[str] | None:
        """``retry(N)`` → ``# retries=N``."""
        if not re.search(r"\bretry\s*\(", stripped) or stripped.startswith(("//", "#")):
            return None
        m = re.search(r"""\bretry\s*\(\s*(\d+)\s*\)""", stripped)
        self._mark_wrapper_context(stripped)
        if m:
            return [f"{indent}# retries={m.group(1)}"]
        return [f"{indent}# retries=0  # set TaskRef.retries manually"]

    def _emit_sleep(self, stripped: str, indent: str) -> list[str] | None:
        """``sleep(N)`` / ``sleep(time: N, unit: …)`` → TaskStep sleep script."""
        if not re.search(r"(?:^|\.)sleep\s*\(", stripped) or stripped.startswith(("//", "#")):
            return None
        # Avoid matching ``TimeUnit.sleep``-style if any; require step-like form.
        if not re.search(r"(?:^|(?:script\.)?)sleep\s*\(", stripped):
            return None
        time_m = re.search(r"""(?:time\s*[:=]\s*)?(\d+)""", stripped)
        unit_m = re.search(
            r"""unit\s*[:=]\s*['"](\w+)['"]""",
            stripped,
            re.IGNORECASE,
        )
        if not time_m:
            return [f'{indent}# TaskStep(script="sleep …")']
        amount = int(time_m.group(1))
        unit_raw = (unit_m.group(1) if unit_m else "SECONDS").upper()
        # Normalize to seconds for the shell sleep command.
        multipliers = {
            "NANOSECONDS": 1e-9,
            "MICROSECONDS": 1e-6,
            "MILLISECONDS": 1e-3,
            "SECONDS": 1,
            "MINUTES": 60,
            "HOURS": 3600,
            "DAYS": 86400,
        }
        secs = amount * multipliers.get(unit_raw, 1)
        secs_s = str(int(secs)) if secs == int(secs) else str(secs)
        return [f'{indent}# TaskStep(script="sleep {secs_s}")']

    def _emit_http_request(self, stripped: str, indent: str) -> list[str]:
        """Best-effort ``httpRequest`` → curl TaskStep stub."""
        url_m = re.search(
            r"""(?:url|URL)\s*[:=]\s*['"]([^'"]+)['"]""",
            stripped,
        )
        method_m = re.search(
            r"""(?:httpMode|method)\s*[:=]\s*['"]([^'"]+)['"]""",
            stripped,
        )
        url = url_m.group(1) if url_m else ""
        method = (method_m.group(1) if method_m else "GET").upper()
        if url:
            return [
                f'{indent}# TaskStep(script="curl -X {method} {url!r}")  '
                f"# auth/body not inferred"
            ]
        return [
            f'{indent}# TaskStep(script="curl …")  '
            f"# httpRequest url/method/auth not fully inferred"
        ]

    def _emit_script_io_step(self, step: str, stripped: str, indent: str) -> list[str] | None:
        """Map script.IO / artifact helpers to structured comments or live Python.

        Only converts bare / simple-assignment lines. Mid-expression uses
        (e.g. ``if (script.fileExists(…))``) return None so the caller keeps
        a TODO rather than corrupting surrounding syntax.
        """
        # Credential binding helpers stay as SecretRef-oriented stubs.
        if step in {"usernamePassword", "string", "file", "sshagent"}:
            keys: list[str] = []
            for pat in (
                r"""usernameVariable\s*:\s*['"]([^'"]+)['"]""",
                r"""passwordVariable\s*:\s*['"]([^'"]+)['"]""",
                r"""variable\s*:\s*['"]([^'"]+)['"]""",
                r"""keyFileVariable\s*:\s*['"]([^'"]+)['"]""",
            ):
                for m in re.finditer(pat, stripped):
                    keys.append(m.group(1))
            keys_repr = "[" + ", ".join(f"'{k}'" for k in keys) + "]"
            return [
                f"{indent}# SecretRef(secret_name='', keys={keys_repr})  " f"# from script.{step}",
            ]

        bare = re.match(
            rf"^(?:(\w+)\s*=\s*)?(?:(?:self\.)?script\.)?{re.escape(step)}\s*\((.*)\)\s*$",
            stripped,
        )
        if not bare:
            return None
        assign = bare.group(1)
        args = bare.group(2).strip()
        prefix = f"{assign} = " if assign else ""

        if step == "readJSON":
            text_m = re.search(r"""text\s*[:=]\s*(.+)(?:,\s*\w+\s*[:=]|$)""", args)
            file_m = re.search(r"""file\s*[:=]\s*(.+)(?:,\s*\w+\s*[:=]|$)""", args)
            if text_m:
                return [f"{indent}{prefix}json.loads({text_m.group(1).strip().rstrip(',')})"]
            if file_m:
                path = file_m.group(1).strip().rstrip(",")
                return [f"{indent}{prefix}json.load(open({path}))"]
            if args:
                return [f"{indent}{prefix}json.loads({args})"]
            return [f"{indent}{prefix}json.loads(...)"]

        if step == "fileExists":
            path = args.strip()
            path_m = re.search(r"""file\s*[:=]\s*(.+)""", args)
            if path_m:
                path = path_m.group(1).strip()
            if path:
                return [f"{indent}{prefix}Path({path}).exists()"]
            return [f"{indent}{prefix}Path(...).exists()"]

        if step in {"readFile", "readYaml"}:
            body = f"# read_file({args})" if args else "# read_file(...)"
            return [f"{indent}{prefix}{body}" if assign else f"{indent}{body}"]

        if step in {"writeFile", "writeYaml", "writeJSON"}:
            body = (
                f"# TaskStep(script=write_file {args})"
                if args
                else "# TaskStep(script=write_file …)"
            )
            return [f"{indent}{body}"]

        if step == "archiveArtifacts":
            return [
                (
                    f"{indent}# TaskDefinition.results stub: archive_artifacts({args})"
                    if args
                    else f"{indent}# TaskDefinition.results stub: archive_artifacts(...)"
                )
            ]
        if step == "junit":
            return [
                (
                    f"{indent}# TaskDefinition.results stub: junit({args})"
                    if args
                    else f"{indent}# TaskDefinition.results stub: junit(...)"
                )
            ]
        if step in {"stash", "unstash"}:
            return [
                (
                    f"{indent}# WorkspaceRef stub: {step}({args})"
                    if args
                    else f"{indent}# WorkspaceRef stub: {step}(...)"
                )
            ]
        if step == "cleanWs":
            return [f"{indent}# WorkspaceRef cleanup: clean_workspace({args})"]
        if step == "checkout":
            return [f"{indent}# TaskRef(task_ref='git-clone')"]

        return None

    def _nudge_shell_body_ctx(self, emitted: str) -> None:
        """Track whether the next shell cmd should be ``# |`` (TaskStep / with*)."""
        stripped = emitted.strip()
        if not stripped:
            return
        if self._after_wrapper_todo or self._with_map_todo:
            self._shell_body_ctx = True
            # Keep flag until a live Python line clears it below.
        if stripped.startswith(
            (
                "# TaskStep",
                "# | ",
                "# SecretRef",
                "# working_dir=",
                "# timeout=",
                "# retries=",
                "# on_error=",
                "# PipelineFragment",
                "# --- Stage:",
                "# ansiColor:",
                "# timestamps:",
                "# WorkspaceRef",
                "# TaskDefinition.results",
                "# TaskRef(",
                "# (Tekton schedules",
                "# TEKTONIZE-TODO: with",
                "# TEKTONIZE-TODO: sh",
                "# TEKTONIZE-TODO: shell command body",
                "# TEKTONIZE-TODO: shell timing body",
                "# TEKTONIZE-TODO: stageWrapper",
            )
        ):
            self._shell_body_ctx = True
            return
        # Live Python or unrelated TODO ends the shell-body context.
        if not stripped.startswith("#") or (
            stripped.startswith("# TEKTONIZE-TODO:")
            and not any(
                x in stripped
                for x in (
                    "-> Tekton wrapper",
                    "-> PipelineFragment.finally_tasks",
                    "with* map-arg",
                    "with*/sh* closure",
                    "shell command",
                    "shell timing",
                    "sshagent",
                    "SecretRef",
                    "env dict",
                    "stageWrapper",
                )
            )
            and not stripped.startswith(("# TEKTONIZE-TODO: with", "# TEKTONIZE-TODO: sh"))
        ):
            self._shell_body_ctx = False
            self._after_wrapper_todo = False

    def detect_jenkins_calls(self, body_text: str) -> list[JenkinsDSLCall]:
        """Detect all Jenkins DSL calls in a method body."""
        calls: list[JenkinsDSLCall] = []
        seen: set[str] = set()
        known = list(STEP_MAPPINGS) + list(TODO_STEPS)

        for step in known:
            if step in seen:
                continue
            if is_jenkins_step_call(body_text, step):
                seen.add(step)
                args = ""
                m = re.search(
                    rf"(?:script\.)?{re.escape(step)}\s*\(([^)]*)\)",
                    _mask_strings_and_comments(body_text),
                )
                # Recover args from the unmasked text at the same span when possible.
                if m:
                    raw = re.search(
                        rf"(?:script\.)?{re.escape(step)}\s*\(([^)]*)\)",
                        body_text,
                    )
                    args = raw.group(1) if raw else ""
                calls.append(JenkinsDSLCall(step_name=step, arguments=args, line=step))

        return calls


def _mask_strings_and_comments(text: str) -> str:
    """Replace string/comment contents with spaces, preserving length/layout."""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        if text.startswith("//", i):
            j = i
            while j < n and text[j] != "\n":
                j += 1
            out.append(" " * (j - i))
            i = j
            continue
        if text.startswith("/*", i):
            j = text.find("*/", i + 2)
            end = n if j < 0 else j + 2
            chunk = text[i:end]
            out.append("".join("\n" if ch == "\n" else " " for ch in chunk))
            i = end
            continue
        if text.startswith('"""', i) or text.startswith("'''", i):
            quote = text[i : i + 3]
            j = i + 3
            while j < n:
                if text.startswith(quote, j):
                    j += 3
                    break
                if text[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                j += 1
            # Keep opening quote so command-style step + string still matches.
            rest = text[i + 3 : j]
            out.append(quote + "".join("\n" if ch == "\n" else " " for ch in rest))
            i = j
            continue
        if text[i] in ("'", '"'):
            quote = text[i]
            j = i + 1
            while j < n:
                if text[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if text[j] == quote:
                    j += 1
                    break
                j += 1
            # Preserve the opening quote character; blank the interior + closer.
            out.append(quote + (" " * (j - i - 1)))
            i = j
            continue
        out.append(text[i])
        i += 1
    return "".join(out)


def is_jenkins_step_call(text: str, step: str) -> bool:
    """True when *step* appears as a Jenkins/plugin call, not a word in a value.

    Recognizes bare and qualified calls (``input(...)``, ``script.build(...)``,
    ``self.script.lock(...) {``), command-style named args (``input message:``),
    and rejects matches inside strings/comments, map keys (``build: true``),
    property/attribute access (``.input``), and identifiers that merely contain
    the step name (``inputHandler``).
    """
    stripped = text.strip()
    if not stripped or stripped.startswith(("//", "#")):
        return False

    masked = _mask_strings_and_comments(stripped)
    # Qualified or bare call / closure opener.
    call_re = re.compile(
        rf"(?<![\w.])(?:(?:self|this|context|steps)\.)*(?:script\.)?"
        rf"{re.escape(step)}\s*(?:\(|\{{)"
    )
    if call_re.search(masked):
        return True

    # Command-style: ``input message: '…'`` / ``build job: 'x'`` / ``lock 'res'``
    cmd_re = re.compile(
        rf"(?<![\w.])(?:(?:self|this|context|steps)\.)*(?:script\.)?"
        rf"{re.escape(step)}\s+"
        rf"(?:[A-Za-z_]\w*\s*:|[\'\"])"
    )
    return cmd_re.search(masked) is not None


__all__ = [
    "STEP_MAPPINGS",
    "TODO_STEPS",
    "JenkinsDSLCall",
    "JenkinsDSLTransformer",
    "TektonMapping",
    "is_jenkins_step_call",
]
