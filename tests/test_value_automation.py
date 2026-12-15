"""Executable regressions for data-oriented conversion gaps."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tektonize.parser.operation_syntax import UnsupportedSyntax
from tektonize.tekton.task_definition import TaskDefinition
from tektonize.transformer.value_expressions import evaluate_expression, parse_expression
from tests.test_automation_acceptance import convert, execute, factory


def payload(task, tmp_path):
    _, outputs = execute(task, tmp_path)
    return json.loads(Path(next(iter(outputs.values()))).read_text())


def test_map_and_index_assignment_preserves_aliases(tmp_path: Path) -> None:
    task = factory(
        tmp_path,
        """def config = [items: []]
        def alias = config.items
        config.enabled = true
        alias << 'first'
        config.items[2] = 'third'
        def previous = config.put('enabled', false)
        assert previous == true
        assert alias == ['first', null, 'third']
        sh('printf ok')
        return config""",
    )
    assert payload(task, tmp_path) == {"items": ["first", None, "third"], "enabled": False}


def test_collection_methods_and_shallow_clone(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path,
        """class Example { def run() {
        def config = [nested: [values: []]]
        def copied = config.clone()
        copied.nested.values.addAll(['a', 'b'])
        copied.extra = 'only-copy'
        def removed = config.nested.values.remove(0)
        assert removed == 'a'
        config.nested.values.add(0, 'z')
        assert config.nested.values.removeElement('b')
        config.putAll([ready:true])
        return [config:config, copied:copied]
    } }""",
    )
    result = ns["Example"]().run()
    assert result == {
        "config": {"nested": {"values": ["z"]}, "ready": True},
        "copied": {"nested": {"values": ["z"]}, "extra": "only-copy"},
    }
    assert result["config"]["nested"] is result["copied"]["nested"]


def test_typed_collection_closures_and_captures(tmp_path: Path) -> None:
    task = factory(
        tmp_path,
        """def count = 0
        def values = [1,2,3].collect { Integer item -> count = count + 1; return item as String }
        def selected = values.findAll { String item -> item != '2' }
        def mapped = [a:1,b:2].collectEntries { String key, Integer item -> [(key): item + 1] }
        assert mapped == [a:2,b:3]
        assert count == 3
        sh("printf '${selected.join(',')}'")""",
    )
    assert execute(task, tmp_path)[0].stdout == "1,3"


def test_data_field_dispatch(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path,
        """class Example {
       List labels = [1,2]
       def run() { def labels = this.labels.collect { it as String }; return labels.join(',') }
    }""",
    )
    assert ns["Example"]().run() == "1,2"


def test_nested_source_calls_keep_evaluation_order_and_lazy_arms(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path,
        """class Example {
        def label(String name) { return sh(script: "printf '${name}'", returnStdout:true) }
        def combine(String a, String b) { return a + b }
        def run() {
          def merged = combine(label('a'), label('b'))
          def skipped = false && label('bad')
          def chosen = true ? label('c') : label('bad')
          assert merged == 'ab'
          sh("printf '${merged}${chosen}'")
        }
    }""",
    )
    task = ns["Example"]().run()
    assert isinstance(task, TaskDefinition)
    assert execute(task, tmp_path)[0].stdout == "abc"


def test_nested_runtime_file_calls(tmp_path: Path) -> None:
    task = factory(
        tmp_path,
        """def result = readJSON(text: readFile('input.json'))
        assert result instanceof Map
        writeFile(file:'output.txt', text:result.value.toString())""",
    )
    (tmp_path / "input.json").write_text('{"value":12}')
    execute(task, tmp_path)
    assert (tmp_path / "output.txt").read_text() == "12"


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("'a::b:'.tokenize(':')", ["a", "b"]),
        ("'a,b,,'.split(',')", ["a", "b"]),
        ("'a,b,,'.split(',', -1)", ["a", "b", "", ""]),
        ("'a,b,c'.split(',', 2)", ["a", "b,c"]),
        ("'abc'.substring(1,3).replace('b','z')", "zc"),
        ("'hELLO'.capitalize()", "HELLO"),
        ("[a:1] instanceof Map", True),
        ("null instanceof String", False),
        ("true instanceof Integer", False),
        ("'12' as Integer", 12),
        ("[a:1] as Map<String, Integer>", {"a": 1}),
    ],
)
def test_value_operations(expression, expected):
    assert evaluate_expression(parse_expression(expression), {}.__getitem__) == expected


def test_unknown_service_is_still_blocked(tmp_path: Path) -> None:
    ns, report, _ = convert(
        tmp_path,
        """class Example {
        Object client
        def run() { def data = client.get('a'); sh(data) }
    }""",
    )
    with pytest.raises(NotImplementedError):
        ns["Example"]().run()
    assert any(
        "data receiver" in issue["message"]
        for f in report["file_results"]
        for issue in f["operation_issues"]
    )


def test_mutable_aliases_across_parallel_rejected(tmp_path: Path) -> None:
    with pytest.raises((NotImplementedError, UnsupportedSyntax)):
        factory(
            tmp_path,
            """def config = [value:1]
           parallel(a: { config.value = 2; sh('a') }, b: { sh("echo ${config.value}") })""",
        )


def test_computed_environment_runs_once_and_restores(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path,
        """class Example {
        def common() { return ['LABEL=common', 'REMOVE='] }
        def extra(String value) { return ["LABEL=${value}", 'PATH+TOOLS=/tools'] }
        def run() {
            def chosen = readFile('label.txt').trim()
            withEnv(common() + extra(chosen)) { sh('printf "%s:%s:%s\\n" "$LABEL" "${REMOVE-unset}" "$PATH"') }
            sh('printf "%s:%s\\n" "$LABEL" "$REMOVE"')
        }
    }""",
    )
    (tmp_path / "label.txt").write_text("chosen\n")
    result, _ = execute(
        ns["Example"]().run(),
        tmp_path,
        extra_env={"LABEL": "original", "REMOVE": "present", "PATH": "/bin"},
    )
    assert result.stdout.splitlines() == ["chosen:unset:/tools:/bin", "original:present"]


def test_source_known_credential_builder(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path,
        """class Example {
        def credentials(String id) { return [string(credentialsId:id, variable:'TOKEN')] }
        def run() {
            def bindings = credentials('logical-token')
            withCredentials(bindings) { sh('printf "%s" "$TOKEN"') }
        }
    }""",
    )
    task = ns["Example"]().run()
    requirement = next(r for r in task.requirements if r["kind"] == "credential")
    assert requirement["credential_id"] == "logical-token"
    assert requirement["variables"] == {"variable": "TOKEN"}
    assert task.bind_credentials(
        {"logical-token": {"secret_name": "token-secret", "keys": {"variable": "token"}}}
    ).to_dict()


def test_parallel_builder_expands_source_known_closures(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path,
        """class Example {
        def branches() {
            return ['first', 'second'].collectEntries { String label -> [(label): { sh("printf '${label}'") }] }
        }
        def run() { def stages = branches(); script.parallel stages }
    }""",
    )
    fragment = ns["Example"]().run()
    assert len(fragment.tasks) == 2
    assert {t.steps[0].script for t in fragment.task_definitions} == {
        "printf 'first'",
        "printf 'second'",
    }
    assert all(not task.run_after for task in fragment.tasks)


def test_runtime_credential_ids_and_parallel_shapes_stay_blocked(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path,
        """class Example {
        def credentials(String id) { return [string(credentialsId:id, variable:'TOKEN')] }
        def run(String selected) { withCredentials(credentials(selected)) { sh('echo ok') } }
    }""",
    )
    with pytest.raises(NotImplementedError, match="source-known"):
        ns["Example"]().run("dynamic")


def test_nested_closure_parameters_shadow_wrapper_params_and_fields(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path,
        """class Example {
        String item = 'field'
        def helper(String item) {
            return ['inside'].collect { String item -> item.toUpperCase() }
        }
        def run() { return helper('outside') }
    }""",
    )
    assert ns["Example"]().run() == ["INSIDE"]


def test_mutation_evaluates_receiver_key_and_value_once_in_order(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path,
        """class Example {
       def key(List log) { log.add('key'); return 'value' }
       def item(List log) { log.add('item'); return 7 }
       def run() {
           def log = []
           def data = [:]
           data[key(log)] = item(log)
           assert log == ['key','item']
           return data.value
       }
    }""",
    )
    assert ns["Example"]().run() == 7


def test_negative_range_uses_receiver_length(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path,
        """class Example { def run() {
        def lines = ['abc!']
        lines[-1] = lines[-1][0..-2]
        return lines
    } }""",
    )
    assert ns["Example"]().run() == ["abc"]


def test_builder_closure_observes_local_reassignment_before_return(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path,
        """class Example {
        def branches() {
            def label = 'before'
            def work = ['only': { sh("echo ${label}") }]
            label = 'after'
            return work
        }
        def run() { parallel branches() }
    }""",
    )
    fragment = ns["Example"]().run()
    assert fragment.task_definitions[0].steps[0].script == "echo after"


def test_each_return_is_local_and_returns_collection(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path,
        """class Example {
        def run() {
            def seen = []
            ['a', 'b'].each { String name -> seen.add(name); return 'ignored' }
            return seen
        }
    }""",
    )
    assert ns["Example"]().run() == ["a", "b"]


def test_multiple_expression_blockers_keep_source_attribution(tmp_path: Path) -> None:
    _, report, _ = convert(
        tmp_path,
        """class Example { def run() {
       def first = unknownOne()
       def second = unknownTwo()
       sh('unused')
    } }""",
    )
    issues = [
        i
        for file in report["file_results"]
        for i in file["operation_issues"]
        if i["reason_code"] == "analysis_blocker"
    ]
    assert any("unknownOne" in issue["message"] and issue["start_line"] == 2 for issue in issues)
    assert any("unknownTwo" in issue["message"] and issue["start_line"] == 3 for issue in issues)


def test_map_get_default_mutates_and_get_or_default_does_not(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path,
        """class Example { def run() {
       def result = [:]
       result.get('items', []).add('value')
       result.getOrDefault('missing', []).add('discarded')
       return result
    } }""",
    )
    assert ns["Example"]().run() == {"items": ["value"]}


def test_parallel_builder_can_fill_a_map_in_a_typed_loop(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path,
        """class Example {
        def branches() {
            def result = [:]
            ['a', 'b'].each { String label -> result[label] = { sh("echo ${label}") } }
            return result
        }
        def run() { parallel branches() }
    }""",
    )
    fragment = ns["Example"]().run()
    assert {t.steps[0].script for t in fragment.task_definitions} == {"echo a", "echo b"}


def test_nested_helper_closure_keeps_captured_assignments(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path,
        """class Example {
        def twice(Closure body) { body(); body() }
        def helper() { def count = 0; twice { count = count + 1 }; return count }
        def run() { return helper() }
    }""",
    )
    assert ns["Example"]().run() == 2


def test_nested_value_call_respects_lexical_methods(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path,
        """class Example {
        def toString() { return 'local' }
        def run() { sh("printf '${this.toString()}'") }
    }""",
    )
    assert execute(ns["Example"]().run(), tmp_path)[0].stdout == "local"


def test_nested_injected_collection_like_method_is_blocked(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path,
        """class Example {
        Object client
        def take(String value) { return value }
        def run() { def result = take(client.get('key')); sh(result) }
    }""",
    )
    with pytest.raises(NotImplementedError, match="data receiver"):
        ns["Example"]().run()


def test_concrete_factory_inputs_keep_alias_identity_and_key_types(tmp_path: Path) -> None:
    shared = {"items": [], 7: "integer-key"}
    task = factory(
        tmp_path,
        """first.items.add('x')
        assert second.items == ['x']
        assert second[7] == 'integer-key'
        sh('printf ok')""",
        "Map first, Map second",
        (shared, shared),
    )
    assert shared["items"] == []  # Constructing the Task never mutates caller data.
    assert execute(task, tmp_path)[0].stdout == "ok"


def test_credential_fields_can_be_computed_from_source_constants(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path,
        """class Example {
        def id() { return 'logical-token' }
        def run() { withCredentials([string(credentialsId:id(), variable:'TOKEN')]) { sh('echo ok') } }
    }""",
    )
    assert (
        next(r for r in ns["Example"]().run().requirements if r["kind"] == "credential")[
            "credential_id"
        ]
        == "logical-token"
    )


def test_parallel_map_can_be_assembled_with_indexed_assignments(tmp_path: Path) -> None:
    fragment = factory(
        tmp_path,
        """def stages = [:]
        stages['a'] = { sh('echo a') }
        stages['b'] = { sh('echo b') }
        script.parallel stages""",
    )
    assert len(fragment.tasks) == 2
    assert {task.steps[0].script for task in fragment.task_definitions} == {"echo a", "echo b"}


def test_scope_builder_does_not_drop_mutation_of_external_data(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path,
        """class Example {
        def branches(Map config) { config.changed = true; return [one:{ sh('echo one') }] }
        def run() { def config = [changed:false]; parallel branches(config); sh("echo ${config.changed}") }
    }""",
    )
    with pytest.raises(NotImplementedError, match="mutates external data"):
        ns["Example"]().run()


def test_assigned_each_returns_original_collection(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path,
        """class Example { def run() {
        def input = [1,2]
        def result = input.each { Integer item -> return 'ignored' }
        result.add(3)
        return input
    } }""",
    )
    assert ns["Example"]().run() == [1, 2, 3]


@pytest.mark.parametrize("expression", ["'2147483648' as Integer", "null as int"])
def test_invalid_integer_coercions_are_explicit(expression: str) -> None:
    with pytest.raises(ValueError):
        evaluate_expression(parse_expression(expression), {}.__getitem__)


@pytest.mark.parametrize(
    "body",
    [
        "items.collect { value -> alias.add(3); return value }",
        "items.each { value -> alias.removeAt(0); alias.add(value) }",
    ],
)
def test_structural_mutation_through_iteration_alias_is_rejected(tmp_path: Path, body: str) -> None:
    ns, _, _ = convert(
        tmp_path,
        "class Example { def run() { def items = [1,2]; def alias = items; " + body + " } }",
    )
    with pytest.raises(ValueError, match="Structural mutation"):
        ns["Example"]().run()


def test_runtime_structural_mutation_stops_before_following_shell(tmp_path: Path) -> None:
    task = factory(
        tmp_path,
        """def items = [1,2]
        items.each { value -> items.add(3) }
        sh('touch unexpected')""",
    )
    result, _ = execute(task, tmp_path, check=False)
    assert result.returncode != 0
    assert "Structural mutation" in result.stderr
    assert not (tmp_path / "unexpected").exists()
