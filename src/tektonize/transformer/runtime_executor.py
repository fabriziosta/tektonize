"""Self-contained function embedded in generated Task scripts.

This function runs only in the Task container, never in the converter/factory.
Keep its imports local so the emitted script needs no tektonize installation.
"""

from __future__ import annotations

from typing import Any

from tektonize.transformer.value_expressions import evaluate_expression


def execute_operations(
    plan: list[dict[str, Any]],
    inputs: dict[str, Any],
    outputs: dict[str, str],
    json_outputs: list[str] | None = None,
    workspace_outputs: list[str] | None = None,
    state_path: str = "",
) -> None:
    import base64
    import json
    import os
    import re
    import subprocess
    import time
    from contextlib import suppress
    from pathlib import Path

    interpolation = re.compile(r"(?<!\x00)\$(?:\{([^}]+)\}|([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*))")
    values = {
        "currentBuild.result": None,
        "currentBuild.currentResult": "SUCCESS",
        "stage_result": "SUCCESS",
        **inputs,
    }
    environment = dict(os.environ)
    active_cwd = os.getcwd()
    remaining = 10000
    versions: dict[int, int] = {}
    returned = False
    if state_path and Path(state_path).exists():
        state = json.loads(Path(state_path).read_text(encoding="utf-8"))
        values.update(state["values"])
        returned = state["returned"]

    class ReturnValue(Exception):
        pass

    def ref(name: str) -> Any:
        if name in values:
            return values[name]
        if name.startswith("env."):
            return environment.get(name[4:], "")
        parts = name.split(".")
        if parts[0] in values:
            result = values[parts[0]]
            for part in parts[1:]:
                result = result[part]
            return result
        raise ValueError(f"Unbound runtime value: {name}")

    def string(obj: Any) -> str:
        if isinstance(obj, bool):
            return "true" if obj else "false"
        if obj is None:
            return ""
        return str(obj)

    def val(spec: dict[str, Any]) -> Any:
        if spec.get("expr") is not None:
            return evaluate_expression(spec["expr"], ref, invoke, versions=versions)
        if not spec["is_literal"]:
            return ref(spec["text"])
        if spec.get("literal_kind") == "json":
            return json.loads(spec["text"])
        text = spec["text"]
        if spec.get("interpolate"):
            text = interpolation.sub(lambda m: string(ref(m[1] or m[2])), text)
        return text.replace("\x00$", "$")

    def run_scoped(items: list[dict[str, Any]], cwd: str) -> Any:
        declarations = {
            op["assign_to"] for op in items if op.get("declares") and op.get("assign_to")
        }
        old = {key: values[key] for key in declarations if key in values}
        try:
            return run(items, cwd)
        finally:
            for key in declarations:
                values.pop(key, None)
            values.update(old)

    def invoke(items: list[dict[str, Any]], arguments: dict[str, Any]) -> Any:
        names = set(arguments) | {"return_value", "_returned_value"}
        saved = {key: values[key] for key in names if key in values}
        values.update(arguments)
        try:
            try:
                return run_scoped(items, active_cwd)
            except ReturnValue:
                return values.get("return_value")
        finally:
            for key in names:
                values.pop(key, None)
            values.update(saved)

    def run(ops: list[dict[str, Any]], cwd: str) -> Any:
        nonlocal active_cwd
        previous = active_cwd
        active_cwd = cwd
        try:
            return run_body(ops, cwd)
        finally:
            active_cwd = previous

    def lifecycle(op: dict[str, Any], cwd: str) -> Any:
        """Run ordered post conditions, preserving the first failure and live state."""
        first_error: Exception | None = None
        result = None
        try:
            result = run_scoped(op["body"], cwd)
        except ReturnValue:
            raise
        except Exception as error:
            first_error = error
        ranks = {"SUCCESS": 0, "UNSTABLE": 1, "FAILURE": 2, "ABORTED": 3}
        for condition, body in op["branches"]:
            status = max(
                values["currentBuild.currentResult"],
                (
                    values["stage_result"]
                    if op["kind"] == "declarative_stage" or op["values"].get("stage")
                    else "SUCCESS"
                ),
                (
                    "ABORTED"
                    if isinstance(first_error, TimeoutError)
                    else "FAILURE" if first_error else "SUCCESS"
                ),
                key=ranks.__getitem__,
            )
            matches = (
                condition in {"always", "cleanup"}
                or (condition == "unsuccessful" and status != "SUCCESS")
                or condition.upper() == status
            )
            if not matches:
                continue
            old_result = values["currentBuild.result"]
            old_current = values["currentBuild.currentResult"]
            values["currentBuild.result"] = values["currentBuild.currentResult"] = status
            try:
                run_scoped(body, cwd)
            except ReturnValue:
                raise
            except Exception as error:
                print("Post condition " + condition + " failed: " + str(error), flush=True)
                if first_error is None:
                    first_error = error
            finally:
                if values["currentBuild.currentResult"] == status:
                    values["currentBuild.result"] = old_result
                    values["currentBuild.currentResult"] = old_current
        if first_error is not None:
            raise first_error
        return result

    def run_body(ops: list[dict[str, Any]], cwd: str) -> Any:
        nonlocal remaining
        last: Any = None
        for op in ops:
            remaining -= 1
            if remaining < 0:
                raise ValueError("Runtime execution limit is 10000 operations")
            kind = op["op"]
            target = op.get("assign_to", "")
            if kind == "ShellOp":
                script = string(val(op["script"]))
                # Jenkins uses the shebang interpreter when one is supplied.
                if script.startswith("#!"):
                    import shlex

                    command = [*shlex.split(script.splitlines()[0][2:]), "-c", script]
                else:
                    command = ["/bin/sh", "-xe", "-c", script]
                import signal

                proc = subprocess.Popen(
                    command,
                    cwd=cwd,
                    env=environment,
                    stdout=subprocess.PIPE if op["return_stdout"] else None,
                    start_new_session=True,
                )
                try:
                    stdout, _ = proc.communicate()
                except BaseException:
                    with suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()
                    raise
                if proc.returncode and not op["return_status"]:
                    raise subprocess.CalledProcessError(proc.returncode, command)
                last = (
                    proc.returncode
                    if op["return_status"]
                    else stdout.decode("utf-8") if op["return_stdout"] else None
                )
                if op.get("trim"):
                    last = last.strip("".join(chr(i) for i in range(33)))
            elif kind == "FileOp":
                action = op["kind"]
                path = Path(cwd, string(val(op["path"]))) if op.get("path") else None
                data = val(op["text"]) if op.get("text") else None
                if action == "pwd":
                    last = cwd
                elif action == "deleteDir":
                    import shutil

                    root = Path(environment["WORKSPACE"]).resolve()
                    current = Path(cwd)
                    if current.is_symlink() or not current.resolve().is_relative_to(root):
                        raise ValueError("deleteDir escaped the shared workspace")
                    for child in current.iterdir():
                        if current.resolve() == root and child.name == ".tektonize-data":
                            continue  # Reserved compiler transport, outside the source workspace view.
                        if child.is_symlink() or not child.is_dir():
                            child.unlink()
                        else:
                            shutil.rmtree(child)
                    last = None
                elif action == "fileExists":
                    assert path is not None
                    last = path.exists()
                elif action.startswith("read"):
                    if path and op.get("encoding") == "base64":
                        raw = base64.b64encode(path.read_bytes()).decode("ascii")
                    else:
                        raw = (
                            path.read_bytes().decode(op.get("encoding", "utf-8"))
                            if path
                            else string(data)
                        )
                    if action == "readJSON":
                        last = json.loads(raw)
                    elif action == "readYaml":
                        import yaml

                        last = yaml.safe_load(raw)
                    else:
                        last = raw
                else:
                    if action == "writeJSON":
                        raw = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
                    elif action == "writeYaml":
                        import yaml

                        raw = yaml.safe_dump(data)
                    else:
                        raw = string(data)
                    if op.get("return_text"):
                        last = raw
                    else:
                        assert path is not None
                        if op.get("encoding") == "base64":
                            path.write_bytes(base64.b64decode(raw, validate=True))
                        elif action == "writeYaml" and not op.get("overwrite"):
                            with path.open("x", encoding="utf-8") as stream:
                                stream.write(raw)
                        else:
                            path.write_text(raw, encoding=op.get("encoding", "utf-8"))
                        last = None
            elif kind == "SleepOp":
                time.sleep(float(op["seconds"]))
                last = None
            elif kind == "DirScopeOp":
                directory = os.path.join(cwd, op["path"])
                os.makedirs(directory, exist_ok=True)
                last = run_scoped(op["body"], directory)
            elif kind == "EnvScopeOp":
                old = dict(environment)
                for name, spec in op["env"].items():
                    content = string(val(spec))
                    if "+" in name:
                        name = name.split("+", 1)[0]
                        content = content + (
                            os.pathsep + environment[name] if environment.get(name) else ""
                        )
                    if content:
                        environment[name] = content
                    else:
                        environment.pop(name, None)
                try:
                    last = run_scoped(op["body"], cwd)
                finally:
                    environment.clear()
                    environment.update(old)
            elif kind == "CredentialScopeOp":
                old = dict(environment)
                for binding in op["bindings"]:
                    for variable in binding["variables"].values():
                        environment[variable] = os.environ[binding["env_names"][variable]]
                try:
                    last = run_scoped(op["body"], cwd)
                finally:
                    environment.clear()
                    environment.update(old)
            elif kind == "ScopeOp":
                scope = op["kind"]
                opts = op["values"]
                if scope == "return":
                    values["return_value"] = val(opts["value"])
                    raise ReturnValue
                if scope == "declarative_inputs":
                    for name, parameter_type in op["parameter_types"].items():
                        key = "params." + name
                        parameter = ref(key)
                        if parameter_type == "boolean":
                            if isinstance(parameter, str) and parameter in {"true", "false"}:
                                parameter = parameter == "true"
                            if not isinstance(parameter, bool):
                                raise ValueError("Boolean parameter requires true/false: " + name)
                        values[key] = parameter
                        environment[name] = string(parameter)
                    last = run_scoped(op["body"], cwd)
                    if values["currentBuild.currentResult"] in {"FAILURE", "ABORTED"}:
                        raise RuntimeError(
                            "Pipeline result: " + values["currentBuild.currentResult"]
                        )
                elif scope == "declarative_lifecycle":
                    last = lifecycle(op, cwd)
                elif scope == "declarative_stage":
                    if "condition" in opts and not bool(val(opts["condition"])):
                        continue
                    previous_status = values["stage_result"]
                    values["stage_result"] = "SUCCESS"
                    try:
                        last = lifecycle(op, cwd)
                    finally:
                        values["stage_result"] = previous_status
                elif scope == "assign":
                    last = val(opts["value"])
                elif scope == "environment":
                    entries = val(opts["entries"])
                    if not isinstance(entries, list) or len(entries) > 1000:
                        raise ValueError("withEnv requires at most 1000 strings")
                    updates = []
                    for entry in entries:
                        if not isinstance(entry, str) or "=" not in entry:
                            raise ValueError("withEnv requires NAME=value strings")
                        name, content = entry.split("=", 1)
                        if not re.fullmatch(r"[A-Za-z_]\w*(?:\+[A-Za-z_]\w*)?", name):
                            raise ValueError("Invalid environment name")
                        updates.append((name, content))
                    old = dict(environment)
                    try:
                        for name, content in updates:
                            if "+" in name:
                                name = name.split("+", 1)[0]
                                content += (
                                    os.pathsep + environment[name] if environment.get(name) else ""
                                )
                            if content:
                                environment[name] = content
                            else:
                                environment.pop(name, None)
                        last = run_scoped(op["body"], cwd)
                    finally:
                        environment.clear()
                        environment.update(old)
                elif scope == "assert":
                    if not val(opts["condition"]):
                        raise AssertionError(string(val(opts["message"])))
                    last = None
                elif scope == "echo":
                    print(string(val(opts["value"])), flush=True)
                    last = None
                elif scope == "error":
                    raise RuntimeError(string(val(opts["value"])))
                elif scope == "if":
                    yes = bool(val(opts["condition"]))
                    last = run_scoped(
                        op["body"] if yes else (op["branches"][0][1] if op["branches"] else []), cwd
                    )
                elif scope == "retry":
                    for attempt in range(opts["attempts"]):
                        try:
                            last = run_scoped(op["body"], cwd)
                            break
                        except TimeoutError:
                            raise
                        except (
                            subprocess.CalledProcessError,
                            RuntimeError,
                            OSError,
                            AssertionError,
                        ):
                            if attempt + 1 == opts["attempts"]:
                                raise
                elif scope == "timeout":
                    import signal

                    duration = sum(
                        float(number) * {"h": 3600, "m": 60, "s": 1}[unit]
                        for number, unit in re.findall(r"([0-9.]+)([hms])", opts["duration"])
                    )
                    old_handler = signal.getsignal(signal.SIGALRM)
                    old_delay, old_interval = signal.getitimer(signal.ITIMER_REAL)
                    started = time.monotonic()

                    def expired(signum: int, frame: Any) -> None:
                        raise TimeoutError("Operation scope timed out")

                    signal.signal(signal.SIGALRM, expired)
                    signal.setitimer(
                        signal.ITIMER_REAL, min(duration, old_delay) if old_delay else duration
                    )
                    try:
                        last = run_scoped(op["body"], cwd)
                    finally:
                        signal.setitimer(signal.ITIMER_REAL, 0)
                        signal.signal(signal.SIGALRM, old_handler)
                        if old_delay:
                            signal.setitimer(
                                signal.ITIMER_REAL,
                                max(0.000001, old_delay - (time.monotonic() - started)),
                                old_interval,
                            )
                elif scope == "loop":
                    iterable = val(opts["iterable"])
                    if not isinstance(iterable, (list, dict)) or len(iterable) > 1000:
                        raise ValueError("Loop requires at most 1000 list/map entries")
                    names = [opts["variable"]] + (
                        [opts["value_variable"]] if opts.get("value_variable") else []
                    )
                    saved = {name: values[name] for name in names if name in values}
                    revision = versions.get(id(iterable), 0)
                    try:
                        for item in iterable:
                            if isinstance(iterable, dict):
                                if len(names) == 2:
                                    values[names[0]], values[names[1]] = item, iterable[item]
                                else:
                                    values[names[0]] = {"key": item, "value": iterable[item]}
                            else:
                                if len(names) > 1:
                                    raise ValueError("List each takes one argument")
                                values[names[0]] = item
                            last = run_scoped(op["body"], cwd)
                            if versions.get(id(iterable), 0) != revision:
                                raise ValueError(
                                    "Structural mutation during collection iteration is unsupported"
                                )
                    finally:
                        for name in names:
                            values.pop(name, None)
                        values.update(saved)
                    if opts.get("returns_iterable"):
                        last = iterable
                elif scope in {"stage", "podTemplate", "container"}:
                    last = run_scoped(op["body"], cwd)
                elif scope == "catch":
                    try:
                        last = run_scoped(op["body"], cwd)
                    except TimeoutError:
                        raise
                    except (subprocess.CalledProcessError, RuntimeError, OSError) as error:
                        print(string(val(opts["message"])) or str(error), flush=True)
                        ranks = {"null": 0, "SUCCESS": 0, "UNSTABLE": 1, "FAILURE": 2}
                        if (
                            ranks[opts["build_result"]]
                            > ranks[values["currentBuild.currentResult"]]
                        ):
                            values["currentBuild.result"] = opts["build_result"]
                            values["currentBuild.currentResult"] = opts["build_result"]
                        if ranks[opts["stage_result"]] > ranks[values["stage_result"]]:
                            values["stage_result"] = opts["stage_result"]
                        last = None
                elif scope == "try":
                    branches = dict(op["branches"])
                    try:
                        try:
                            last = run_scoped(op["body"], cwd)
                        except TimeoutError:
                            raise
                        except (subprocess.CalledProcessError, RuntimeError, OSError) as error:
                            if "catch" not in branches:
                                raise
                            if opts["exception_type"] == "RuntimeException" and not isinstance(
                                error, RuntimeError
                            ):
                                raise
                            key = opts["exception"]
                            old_exception = values.get(key)
                            present = key in values
                            values[key] = {"message": str(error)}
                            try:
                                last = run_scoped(branches["catch"], cwd)
                            finally:
                                if present:
                                    values[key] = old_exception
                                else:
                                    values.pop(key, None)
                    finally:
                        run_scoped(branches.get("finally", []), cwd)
                elif scope == "bindings":
                    old_values = dict(values)
                    values.update({k: val(v) for k, v in opts.items()})
                    try:
                        last = run_scoped(op["body"], cwd)
                    except ReturnValue:
                        last = values.get("return_value")
                    finally:
                        local_names = (
                            set(opts)
                            | set(op.get("local_names", []))
                            | {
                                key
                                for key in values
                                if key.startswith("_wrapper_") and key not in old_values
                            }
                        )
                        for key in set(values) | set(old_values):
                            if key in local_names or key in {"return_value", "_returned_value"}:
                                if key in old_values:
                                    values[key] = old_values[key]
                                else:
                                    values.pop(key, None)
                elif scope == "wrapper":
                    try:
                        last = run_scoped(op["body"], cwd)
                    except ReturnValue:
                        if not opts.get("closure"):
                            raise
                        last = values.pop("return_value", None)
                else:
                    raise ValueError(f"Unsupported runtime scope: {scope}")
            else:
                raise ValueError(f"Unsupported runtime operation: {kind}")
            if target:
                values[target] = last
        return last

    try:
        if not returned:
            last_value = run(plan, os.getcwd())
            values["return_value"] = last_value
    except ReturnValue:
        returned = True
    if state_path:
        state_file = Path(state_path)
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(
            json.dumps({"values": values, "returned": returned}), encoding="utf-8"
        )
        state_file.chmod(0o600)
    for name, path in outputs.items():
        if name not in values:
            raise ValueError(f"Result has no producer on this path: {name}")
        result = values[name]
        if name in (workspace_outputs or []):
            import hashlib

            directory = Path(environment["TEKTONIZE_DATA_DIRECTORY"])
            directory.mkdir(parents=True, exist_ok=True)
            payload = directory / (hashlib.sha256(name.encode()).hexdigest()[:20] + ".json")
            payload.write_text(json.dumps(result), encoding="utf-8")
            Path(path).write_text(str(payload), encoding="utf-8")
            continue
        Path(path).write_text(
            (
                json.dumps(result)
                if name in (json_outputs or []) or isinstance(result, (dict, list))
                else string(result)
            ),
            encoding="utf-8",
        )

    if values["currentBuild.currentResult"] == "FAILURE":
        raise RuntimeError("Modeled build result: FAILURE")
