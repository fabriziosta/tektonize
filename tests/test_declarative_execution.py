"""Execute the emitted artifact to verify state, guards, dependencies and cleanup."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.test_automation_acceptance import execute
from tests.test_declarative import convert


@pytest.mark.parametrize("enabled", [True, False])
def test_sequential_state_aliases_guards_and_empty_values(tmp_path: Path, enabled: bool) -> None:
    model, report, _ = convert(
        tmp_path,
        """def call() {
      Map state = [name: 'old', entries: []]
      def alias = state
      pipeline {
        agent any
        parameters { booleanParam(name: 'RUN', defaultValue: true) }
        stages {
          stage('produce') {
            when { expression { return params.RUN } }
            steps { script { state.name = 'new'; state.entries.add('item') } }
            post { always { echo "stage:${state.name}" } }
          }
          stage('consume') { steps {
            assert alias.name == state.name
            echo "value:${state.name}:${state.entries.size()}"
          } }
        }
        post { cleanup { echo "cleanup:${state.name}" }; always { echo 'always' } }
      }
    }""",
    )
    assert model.execution["status"] == "supported", model.execution
    assert model.execution["required_inputs"] == []
    fragment = model.build(inputs={"params.RUN": enabled})
    result, _ = execute(fragment.task_definitions[0], tmp_path)
    expected = (
        ["stage:new", "value:new:1", "always", "cleanup:new"]
        if enabled
        else ["value:old:0", "always", "cleanup:old"]
    )
    assert result.stdout.splitlines() == expected
    assert report["file_results"][0]["declarative_pipelines"][0]["execution_status"] == "supported"
    from jsonschema import Draft4Validator

    schema = json.loads(
        (Path(__file__).parent / "fixtures/tekton-v0.65.2/swagger.json").read_text()
    )
    # The upstream Swagger exposes ParamValue's Go fields, not its custom JSON
    # representation. Apply its documented wire types for this one definition.
    # https://tekton.dev/docs/pipelines/pipelines/#specifying-parameters
    schema["definitions"]["v1.ParamValue"] = {
        "oneOf": [
            {"type": "string"},
            {"type": "array", "items": {"type": "string"}},
            {"type": "object", "additionalProperties": {"type": "string"}},
        ]
    }
    Draft4Validator({**schema, "$ref": "#/definitions/v1.Pipeline"}).validate(
        fragment.to_pipeline()
    )


def test_failure_preserves_partial_state_and_continues_post_conditions(tmp_path: Path) -> None:
    model, _, _ = convert(
        tmp_path,
        """def call() {
      Map state = [:]
      pipeline { stages {
        stage('provision') {
          steps { script { state.host = 'allocated'; sh 'exit 7' } }
          post {
            cleanup { echo "stage-cleanup:${state.host}" }
            failure { echo 'stage-failure' }
            always { echo 'stage-always'; error 'post-failed' }
          }
        }
        stage('unreachable') { steps { error 'must not run' } }
      }
      post {
        cleanup { echo "cleanup:${state.host}" }
        failure { echo "failure:${currentBuild.currentResult}" }
        always { echo 'pipeline-always' }
      } }
    }""",
    )
    assert model.execution["status"] == "supported", model.execution
    result, _ = execute(model.build().task_definitions[0], tmp_path, check=False)
    assert result.returncode != 0
    assert result.stdout.splitlines() == [
        "stage-always",
        "Post condition always failed: post-failed",
        "stage-failure",
        "stage-cleanup:allocated",
        "pipeline-always",
        "failure:FAILURE",
        "cleanup:allocated",
    ]
    assert "exit status 7" in result.stderr
    assert "RuntimeError: must not run" not in result.stderr


def test_post_failure_changes_later_conditions(tmp_path: Path) -> None:
    model, _, _ = convert(
        tmp_path,
        """def call() { pipeline {
      stages { stage('ok') { steps { echo 'body' } } }
      post {
        success { echo 'must not run' }
        always { error 'broken' }
        failure { echo 'failed' }
        unsuccessful { echo 'unsuccessful' }
        cleanup { echo 'cleanup' }
      }
    } }""",
    )
    result, _ = execute(model.build().task_definitions[0], tmp_path, check=False)
    assert result.returncode != 0
    assert result.stdout.splitlines() == [
        "body",
        "Post condition always failed: broken",
        "failed",
        "unsuccessful",
        "cleanup",
    ]


def test_boolean_parameter_transport_and_stage_environment(tmp_path: Path) -> None:
    model, _, _ = convert(
        tmp_path,
        """def call() { pipeline {
      parameters { booleanParam(name:'RUN', defaultValue:true) }
      environment { MARK = 'global' }
      stages {
        stage('skipped') { when { expression { params.RUN } }; steps { echo 'must not run' } }
        stage('env') { environment { MARK = 'stage' }; steps { sh 'printf "%s\\n" "$MARK"' }
          post { always { sh 'printf "%s\\n" "$MARK"' } }
        }
      }
      post { cleanup { sh 'printf "%s:%s\\n" "$MARK" "$RUN"' } }
    } }""",
    )
    assert model.execution["status"] == "supported", model.execution
    task = model.build().task_definitions[0]
    substitutions = {
        name: "false" for name, text in task.steps[0].env.items() if text == "$(params.RUN)"
    }
    result, _ = execute(task, tmp_path, extra_env=substitutions)
    assert result.stdout.splitlines() == ["stage", "stage", "global:false"]


@pytest.mark.parametrize(
    "fragment",
    [
        "options { timeout(time:1, unit:'SECONDS') }",
        "tools { arbitrary 'version' }",
        "agent { kubernetes { yaml 'opaque' } }",
        "post { changed { echo 'history' } }",
        "triggers { cron '* * * * *' }",
        "environment { MARK = params.SETTINGS.name }",
    ],
)
def test_unsupported_lifecycle_directives_fail_closed(tmp_path: Path, fragment: str) -> None:
    model, _, _ = convert(
        tmp_path,
        "def call() { pipeline { "
        + fragment
        + "\nstages { stage('x') { steps { echo 'ok' } } } } }",
    )
    assert model.execution["status"] == "blocked"
    with pytest.raises(NotImplementedError, match="lifecycle"):
        model.to_pipeline()


@pytest.mark.parametrize(
    "body",
    [
        "stage('a') { when { expression { params.RUN } }; steps { result = 'made' } }; stage('b') { steps { echo result } }",
        "stage('a') { steps { result = sh(script:'printf ok',returnStdout:true) }; post { always { echo result } } }",
    ],
)
def test_conditional_or_failure_only_producers_are_not_fabricated_inputs(
    tmp_path: Path, body: str
) -> None:
    model, _, _ = convert(tmp_path, "def call() { pipeline { stages { " + body + " } } }")
    assert model.execution["status"] == "blocked", model.execution
    assert any("unresolved producer: result" in b["message"] for b in model.execution["blockers"])


def test_factory_getter_and_typed_receiver_use_source_identity(tmp_path: Path) -> None:
    model, _, _ = convert(
        tmp_path,
        """import demo.Maker
    def call() {
      Maker factory = new Maker('hello')
      pipeline { stages { stage('arbitrary') { steps { factory.worker.perform 'world' } } } }
    }""",
        {
            "src/demo/Maker.groovy": """package demo
        class Maker {
          final String prefix
          Maker(String prefix) { this.prefix = prefix }
          Worker getWorker() { return new Worker(prefix) }
        }""",
            "src/demo/Worker.groovy": """package demo
        class Worker {
          final String greeting
          Worker(String greeting) { this.greeting = greeting }
          def perform(String subject) { echo "${greeting}:${subject}" }
        }""",
        },
    )
    assert model.execution["status"] == "supported", model.execution
    result, _ = execute(model.build().task_definitions[0], tmp_path)
    assert result.stdout.strip() == "hello:world"
    assert {e.get("target") for e in model.dependencies} >= {
        "demo.Maker.<init>",
        "demo.Maker.getWorker",
        "demo.Worker.<init>",
        "demo.Worker.perform",
    }
    assert model.stages[0]["status"] == "supported"


@pytest.mark.parametrize(
    "declaration,ctor,field",
    [
        ("new Worker('bad')", "Worker(Map config) { this.message = 'ok' }", "final String message"),
        (
            "new Worker()",
            "Worker() { sh 'side effect'; this.message = 'ok' }",
            "final String message",
        ),
        ("new Worker()", "Worker() { this.message = 'ok' }", "String message"),
    ],
)
def test_unproven_objects_and_constructor_effects_remain_blocked(
    tmp_path: Path, declaration: str, ctor: str, field: str
) -> None:
    model, _, _ = convert(
        tmp_path,
        f"""import demo.Worker
    def call() {{ Worker service = {declaration}
      pipeline {{ stages {{ stage('x') {{ steps {{ service.perform() }} }} }} }}
    }}""",
        {
            "src/demo/Worker.groovy": f"package demo\nclass Worker {{ {field}\n{ctor}\ndef perform() {{ echo message }} }}"
        },
    )
    assert model.execution["status"] == "blocked"
    assert model.dependencies
    with pytest.raises(NotImplementedError):
        model.build()


@pytest.mark.parametrize(
    "extra",
    [
        "static { println 'side effect' }",
        "{ println 'side effect' }",
        "static Object hidden = arbitraryCall()",
    ],
)
def test_class_initializers_are_not_dropped(tmp_path: Path, extra: str) -> None:
    model, _, _ = convert(
        tmp_path,
        """import demo.Worker
    def call() { Worker service = new Worker()
      pipeline { stages { stage('x') { steps { service.perform() } } } }
    }""",
        {
            "src/demo/Worker.groovy": "package demo\nclass Worker {\n"
            + extra
            + "\ndef perform() { echo 'ok' }\n}"
        },
    )
    assert model.execution["status"] == "blocked", model.execution
    assert "initializer" in str(model.execution["blockers"])


@pytest.mark.parametrize(
    "body",
    [
        "service.perform(); Worker service = new Worker()",
        "Worker service = new Worker(); service = unknown",
        "Worker service = new Worker(); ['x'].each { service -> service.perform() }",
        "Worker service = new Worker(); echo service",
    ],
)
def test_receiver_order_shadowing_reassignment_and_escapes(tmp_path: Path, body: str) -> None:
    model, _, _ = convert(
        tmp_path,
        "import demo.Worker\ndef call() { "
        + body
        + "\npipeline { stages { stage('x') { steps { echo 'ok' } } } } }",
        {
            "src/demo/Worker.groovy": "package demo\nclass Worker { def perform() { echo 'ok' } }",
        },
    )
    assert model.execution["status"] == "blocked", model.execution


def test_script_return_remains_local_and_pipeline_continues(tmp_path: Path) -> None:
    model, _, _ = convert(
        tmp_path,
        """def call() { pipeline { stages {
      stage('one') { steps { script { return 'local' }; echo 'after' } }
      stage('two') { steps { echo 'next' } }
    }; post { always { echo 'post' } } } }""",
    )
    result, _ = execute(model.build().task_definitions[0], tmp_path)
    assert result.stdout.splitlines() == ["after", "next", "post"]


def test_stage_warning_status_and_environment_post(tmp_path: Path) -> None:
    model, _, _ = convert(
        tmp_path,
        """def call() { pipeline { stages {
      stage('one') { environment { MARK = 'one' }; steps {
        catchError(buildResult:'SUCCESS', stageResult:'FAILURE', catchInterruptions:false) { error 'caught' }
      }; post { failure { echo "failed:${env.MARK}" }; success { echo 'must not run' } } }
      stage('two') { steps { echo 'next' }; post { success { echo 'second-success' } } }
    }; post { success { echo 'pipeline-success' } } } }""",
    )
    assert model.execution["status"] == "supported", model.execution
    result, _ = execute(model.build().task_definitions[0], tmp_path)
    assert result.stdout.splitlines() == [
        "caught",
        "failed:one",
        "next",
        "second-success",
        "pipeline-success",
    ]


def test_conditional_post_does_not_establish_downstream_producer(tmp_path: Path) -> None:
    model, _, _ = convert(
        tmp_path,
        """def call() { pipeline { stages {
      stage('one') { steps { echo 'ok' }; post { failure { result = 'only on failure' } } }
      stage('two') { steps { echo result } }
    } } }""",
    )
    assert model.execution["status"] == "blocked"
    assert "unresolved producer: result" in str(model.execution["blockers"])
