"""Source factory dispatch uses constructors and cache evidence, never class names."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.test_automation_acceptance import execute
from tests.test_declarative import convert

SOURCES = {
    "src/demo/Channel.groovy": """package demo
    class Channel {
      private final String prefix
      Channel(String prefix) { this.prefix = prefix }
      String decorate(String text) { return prefix + text }
    }""",
    "src/demo/BaseWorker.groovy": """package demo
    abstract class BaseWorker {
      protected final Channel channel
      BaseWorker(Channel channel) { this.channel = channel }
      def perform(String text) { echo channel.decorate(text) }
    }""",
    "src/demo/Worker.groovy": """package demo
    class Worker extends BaseWorker {
      Worker(Channel channel) { super(channel) }
    }""",
    "src/demo/Registry.groovy": """package demo
    class Registry {
      private Worker cached = null
      private final Channel channel
      Registry() { this('prefix:') }
      Registry(String prefix) { this(new Channel(prefix)) }
      Registry(Channel channel) { this.channel = channel }
      Worker getWorker() {
        if (!this.cached) { this.cached = new Worker(channel) }
        return this.cached
      }
    }""",
}


def test_delegation_lazy_cache_inheritance_and_injected_receiver(tmp_path: Path) -> None:
    model, _, _ = convert(
        tmp_path,
        """import demo.Registry
    def call() {
      Registry registry = new Registry()
      pipeline { stages {
        stage('first') { steps { registry.worker.perform 'one' } }
        stage('second') { steps { registry.worker.perform 'two' } }
      } }
    }""",
        SOURCES,
    )
    assert model.execution["status"] == "supported", model.execution
    result, _ = execute(model.build().task_definitions[0], tmp_path)
    assert result.stdout.splitlines() == ["prefix:one", "prefix:two"]
    assert {edge["kind"] for edge in model.dependencies} >= {
        "constructor_delegation",
        "lazy_getter",
        "factory_contract",
    }
    contract = next(edge for edge in model.dependencies if edge["kind"] == "factory_contract")
    assert contract["status"] == "inspection_only"
    assert contract["lazy_getters"][0]["target"] == "demo.Worker"


def test_factory_contract_remains_visible_for_an_invalid_constructor_call(tmp_path: Path) -> None:
    model, _, output = convert(
        tmp_path,
        """import demo.Registry
    def call() { Registry factory = new Registry([unexpected: true])
      pipeline { stages { stage('x') { steps { factory.worker.perform 'x' } } } }
    }""",
        SOURCES,
        intermediates=False,
    )
    assert model.execution["status"] == "blocked"
    blocker = model.execution["blockers"][0]
    assert "constructor signature" in blocker["message"]
    detail = blocker["dependencies"][0]
    assert detail["provided_types"] == ["dict"]
    assert len(detail["candidates"]) == 3
    contract = next(edge for edge in model.dependencies if edge["kind"] == "factory_contract")
    assert contract["status"] == "inspection_only"
    assert contract["constructors"][1]["delegations"][0]["kind"] == "this"
    assert contract["lazy_getters"][0]["cache_field"] == "cached"
    assert not (output / "03_transformed").exists()
    with pytest.raises(NotImplementedError, match="constructor signature"):
        model.build()


@pytest.mark.parametrize(
    "condition", ["!this.cached", "this.cached == null", "null == this.cached"]
)
def test_cache_returns_same_proven_identity(condition: str) -> None:
    from tektonize.parser.groovy_ast import GroovyParser
    from tektonize.transformer.library_index import build_library_index
    from tektonize.transformer.source_receivers import ReceiverResolver

    sources = dict(SOURCES)
    sources["src/demo/Registry.groovy"] = sources["src/demo/Registry.groovy"].replace(
        "!this.cached", condition
    )
    parsed = [GroovyParser().parse_source(text, path) for path, text in sources.items()]
    resolver = ReceiverResolver(build_library_index(parsed), "entry")
    factory = resolver.expression("new Registry()", "demo.Registry", {})
    first = resolver.property(factory, "worker", 0)
    assert resolver.property(factory, "worker", 0) is first


@pytest.mark.parametrize(
    "replacement",
    [
        "if (!this.cached) { echo 'effect'; this.cached = new Worker(channel) }; return this.cached",
        "if (!this.cached) { this.cached = new Worker(channel) } else { echo 'effect' }; return this.cached",
        "if (params.SELECT) { this.cached = new Worker(channel) }; return this.cached",
        "if (!this.cached) { this.cached = new Worker(channel) }; return new Worker(channel)",
    ],
)
def test_cache_patterns_with_extra_effects_or_dynamic_guards_block(
    tmp_path: Path, replacement: str
) -> None:
    sources = dict(SOURCES)
    sources["src/demo/Registry.groovy"] = sources["src/demo/Registry.groovy"].replace(
        "if (!this.cached) { this.cached = new Worker(channel) }\n        return this.cached",
        replacement,
    )
    model, _, _ = convert(
        tmp_path,
        """import demo.Registry
      def call() { Registry factory = new Registry()
        pipeline { stages { stage('x') { steps { factory.worker.perform('x') } } } }
      }""",
        sources,
    )
    assert model.execution["status"] == "blocked", model.execution
    assert "pure source expression" in str(model.execution["blockers"])


@pytest.mark.parametrize(
    "extra",
    [
        "void clear() { this.cached = null }",
        "void setCached(Worker value) { cached = value }",
        "void setProperty(String name, value) { cached = value }",
        "void change() { this.cached += null }",
        "void change() { this.cached++ }",
        "void change() { --cached }",
    ],
)
def test_cache_with_another_writer_stays_blocked(tmp_path: Path, extra: str) -> None:
    sources = dict(SOURCES)
    sources["src/demo/Registry.groovy"] = sources["src/demo/Registry.groovy"].replace(
        "Worker getWorker()", extra + "\n      Worker getWorker()"
    )
    model, _, _ = convert(
        tmp_path,
        """import demo.Registry
      def call() { Registry factory = new Registry()
        pipeline { stages { stage('x') { steps { factory.worker.perform('x') } } } }
      }""",
        sources,
    )
    assert model.execution["status"] == "blocked"
    assert "other writers" in str(model.execution["blockers"])


def test_constructor_effects_are_not_hoisted_from_skipped_lazy_getter(tmp_path: Path) -> None:
    sources = dict(SOURCES)
    sources["src/demo/Worker.groovy"] = sources["src/demo/Worker.groovy"].replace(
        "super(channel)", "super(channel); echo 'constructed'"
    )
    model, _, _ = convert(
        tmp_path,
        """import demo.Registry
      def call() { Registry factory = new Registry()
        pipeline { stages { stage('x') {
          when { expression { false } }; steps { factory.worker.perform('x') }
        } } }
      }""",
        sources,
    )
    assert model.execution["status"] == "blocked"
    assert "unsupported effects" in str(model.execution["blockers"])


def test_constructor_cycle_is_bounded(tmp_path: Path) -> None:
    sources = dict(SOURCES)
    sources["src/demo/Registry.groovy"] = sources["src/demo/Registry.groovy"].replace(
        "this(new Channel(prefix))", "this()"
    )
    model, _, _ = convert(
        tmp_path,
        """import demo.Registry
      def call() { Registry factory = new Registry()
        pipeline { stages { stage('x') { steps { factory.worker.perform('x') } } } }
      }""",
        sources,
    )
    assert model.execution["status"] == "blocked"
    assert "delegation cycle" in str(model.execution["blockers"])


def test_inherited_initializer_order_and_private_constructor_fields(tmp_path: Path) -> None:
    model, _, _ = convert(
        tmp_path,
        """import demo.Child
      def call() { Child service = new Child()
        pipeline { stages { stage('x') { steps { service.perform() } } } }
      }""",
        {
            "src/demo/Parent.groovy": """package demo
        class Parent { protected String base
          Parent() { this.base = 'parent' }
        }""",
            "src/demo/Child.groovy": """package demo
        class Child extends Parent { private String label = this.base + ':child'
          def perform() { echo label }
        }""",
        },
    )
    assert model.execution["status"] == "supported", model.execution
    result, _ = execute(model.build().task_definitions[0], tmp_path)
    assert result.stdout.strip() == "parent:child"


def test_missing_parsed_constructor_never_becomes_an_implicit_default() -> None:
    from tektonize.parser.groovy_ast import GroovyParser
    from tektonize.parser.operation_syntax import UnsupportedSyntax
    from tektonize.transformer.library_index import build_library_index
    from tektonize.transformer.source_receivers import ReceiverResolver

    parsed = GroovyParser().parse_source(
        "class Thing { Thing() { echo 'effect' } }", "Thing.groovy"
    )
    parsed.classes[0].constructors.clear()
    resolver = ReceiverResolver(build_library_index([parsed]), "entry")
    with pytest.raises(UnsupportedSyntax, match="constructors are incomplete"):
        resolver.expression("new Thing()", "Thing", {})


def test_injected_interface_dispatch_uses_the_constructed_implementation(tmp_path: Path) -> None:
    sources = dict(SOURCES)
    sources["src/demo/IChannel.groovy"] = (
        "package demo\ninterface IChannel { String decorate(String text) }"
    )
    sources["src/demo/Channel.groovy"] = sources["src/demo/Channel.groovy"].replace(
        "class Channel {", "class Channel implements IChannel {"
    )
    sources["src/demo/BaseWorker.groovy"] = sources["src/demo/BaseWorker.groovy"].replace(
        "Channel channel", "IChannel channel"
    )
    sources["src/demo/Registry.groovy"] = sources["src/demo/Registry.groovy"].replace(
        "Registry(Channel channel)", "Registry(IChannel channel)"
    )
    model, _, _ = convert(
        tmp_path,
        """import demo.Registry
      def call() { Registry services = new Registry()
        pipeline { stages { stage('x') { steps { services.worker.perform('value') } } } }
      }""",
        sources,
    )
    assert model.execution["status"] == "supported", model.execution
    result, _ = execute(model.build().task_definitions[0], tmp_path)
    assert result.stdout.strip() == "prefix:value"


def test_explicit_same_name_method_is_not_repaired_into_constructor() -> None:
    from tektonize.parser.groovy_ast import GroovyParser

    source = "class Thing { private String value\n void Thing() { echo 'ordinary method' } }"
    cls = GroovyParser().parse_source(source, "Thing.groovy").classes[0]
    assert not cls.constructors
    assert any(m.name == "Thing" and not m.is_constructor for m in cls.methods)


@pytest.mark.parametrize("call", ["label()", "this.label()"])
def test_inherited_method_retains_virtual_dispatch(tmp_path: Path, call: str) -> None:
    model, _, _ = convert(
        tmp_path,
        """import demo.Child
      def call() { Child service = new Child()
        pipeline { stages { stage('x') { steps { service.perform() } } } }
      }""",
        {
            "src/demo/Parent.groovy": """package demo
        class Parent {
          String label() { return 'parent' }
          def perform() { echo """
            + call
            + """ }
        }""",
            "src/demo/Child.groovy": """package demo
        class Child extends Parent {
          String label() { return 'child' }
        }""",
        },
    )
    assert model.execution["status"] == "supported", model.execution
    result, _ = execute(model.build().task_definitions[0], tmp_path)
    assert result.stdout.strip() == "child"


def test_constructor_field_read_does_not_call_custom_getter(tmp_path: Path) -> None:
    model, _, _ = convert(
        tmp_path,
        """import demo.Worker
      def call() { Worker worker = new Worker()
        pipeline { stages { stage('x') { steps { worker.perform() } } } }
      }""",
        {
            "src/demo/Worker.groovy": """package demo
        class Worker {
          private String value = 'field'
          private String label = this.value + ':label'
          String getValue() { return 'getter' }
          def perform() { echo label }
        }""",
        },
    )
    assert model.execution["status"] == "supported", model.execution
    result, _ = execute(model.build().task_definitions[0], tmp_path)
    assert result.stdout.strip() == "field:label"


def test_constructor_cannot_inject_an_incompatible_field_type(tmp_path: Path) -> None:
    sources = dict(SOURCES)
    sources["src/demo/BaseWorker.groovy"] = sources["src/demo/BaseWorker.groovy"].replace(
        "protected final Channel channel", "protected final Worker channel"
    )
    model, _, _ = convert(
        tmp_path,
        """import demo.Registry
      def call() { Registry factory = new Registry()
        pipeline { stages { stage('x') { steps { factory.worker.perform('x') } } } }
      }""",
        sources,
    )
    assert model.execution["status"] == "blocked"
    assert "field type is not proven" in str(model.execution["blockers"])


def test_unmodeled_trait_initialization_cannot_be_dropped(tmp_path: Path) -> None:
    model, _, _ = convert(
        tmp_path,
        """import demo.Worker
      def call() { Worker worker = new Worker()
        pipeline { stages { stage('x') { steps { worker.perform() } } } }
      }""",
        {
            "src/demo/Worker.groovy": """package demo
        class Worker implements Setup { def perform() { echo 'work' } }""",
            "src/demo/Setup.groovy": """package demo
        trait Setup {
          String state = announce()
          String announce() { println 'initializing'; return 'ready' }
        }""",
        },
    )
    assert model.execution["status"] == "blocked"
    assert "interface/trait initialization" in str(model.execution["blockers"])
