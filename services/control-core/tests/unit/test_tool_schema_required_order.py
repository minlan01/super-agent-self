"""Guard: tool params_schema ``required`` declaration-order contracts (#13).

The schemas are hand-written dicts and are sent to the LLM verbatim
(kernel/tool_router takes them as-is), so the declared order is the wire
order. The authoritative schema lives on the registry entry
(``@tool_registry.register(params_schema=...)`` overrides the class
attribute, which stays empty for most tools) -- so every assertion below
reads ``tool_registry._tools``, never the class/instance attribute.

Pinned here:
- every ``required`` entry exists in ``properties``;
- ``required`` stays a list (a set would make wire order nondeterministic);
- for the three workhorse tools, ``required`` is pinned to a literal order;
- across all shipped tools, ``required`` follows the properties declaration
  order.

Tools are enumerated via ToolBase subclasses instead of the unified-registry
singleton's entry list: other unit tests mutate the shared registry's enabled
state, and subclass enumeration with a ``packages.`` module filter stays
deterministic.
"""

import importlib
import pkgutil

import pytest

from packages.executor.tools.base import ToolBase
from packages.policy.unified_registry import tool_registry

# Declaration-order sample: the three workhorse tools called every turn.
# Literal required orders read off tool_registry._tools.
SAMPLE_REQUIRED = {
    "file.write_markdown": ["output_path", "content"],
    "shell.execute": ["command"],
    "web.search": ["query"],
}


def _import_tool_modules() -> None:
    """Import every executor tool module so they register with the registry."""
    import packages.executor.tools as tools_pkg

    for mod in pkgutil.iter_modules(tools_pkg.__path__):
        try:
            importlib.import_module(f"packages.executor.tools.{mod.name}")
        except ValueError as exc:
            # Some unit tests drop these modules from sys.modules; re-importing
            # re-runs the module-level @register and trips the duplicate-name
            # guard. The first import already registered everything we need.
            if "already registered" in str(exc):
                continue
            raise


def _iter_tool_classes():
    _import_tool_modules()

    def walk(cls):
        for sub in cls.__subclasses__():
            # Other unit tests define throwaway ToolBase subclasses in-process;
            # only real shipped tools (packages.*) are under contract here.
            if sub.__module__.startswith("packages."):
                yield sub
            yield from walk(sub)

    yield from walk(ToolBase)


def _registry_schema(name: str) -> dict | None:
    """Wire schema of a registered tool (None when the tool has no schema)."""
    entry = tool_registry._tools.get(name)
    if entry is None:
        return None
    return entry.params_schema or None


@pytest.mark.unit
class TestRequiredSchemaContracts:
    def test_required_entries_exist_in_properties(self):
        for cls in _iter_tool_classes():
            name = cls.name or cls.__name__
            schema = _registry_schema(name)
            if not schema:
                continue
            required = schema.get("required")
            if not required:
                continue
            assert isinstance(required, list), (
                f"{name}: required must be a list (set order is nondeterministic), "
                f"got {type(required).__name__}"
            )
            properties = schema.get("properties", {})
            for key in required:
                assert key in properties, f"{name}: required '{key}' missing from properties"

    @pytest.mark.parametrize("tool_name", sorted(SAMPLE_REQUIRED))
    def test_required_pinned_literal_order(self, tool_name):
        schema = _registry_schema(tool_name)
        assert schema, f"tool {tool_name} has no registry params_schema"
        required = schema.get("required")
        assert required, f"{tool_name}: required must be non-empty"
        assert required == SAMPLE_REQUIRED[tool_name], (
            f"{tool_name}: required drifted to {required}, expected "
            f"{SAMPLE_REQUIRED[tool_name]}"
        )

    def test_required_follows_declaration_order_across_tools(self):
        checked = 0
        for cls in _iter_tool_classes():
            name = cls.name or cls.__name__
            schema = _registry_schema(name)
            if not schema:
                continue
            required = schema.get("required") or []
            if not required:
                continue
            properties = schema.get("properties", {})
            declared_order = [k for k in properties if k in set(required)]
            assert required == declared_order, (
                f"{name}: required order {required} does not match "
                f"properties declaration order {declared_order}"
            )
            checked += 1
        assert checked >= len(SAMPLE_REQUIRED), (
            f"expected at least {len(SAMPLE_REQUIRED)} tools with a required "
            f"list, got {checked}"
        )
