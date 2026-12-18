"""The tool definitions every brain turn carries stay small (T-045, part 2).

The model reads the definitions of all orchestra tools on every turn (cached, but read). The
JSON schema pydantic writes for a work order spends a lot of space on generated ``title``
annotations that tell the model nothing, so the registry strips them.
"""

import json
from typing import Any, cast

from orchestra.mcp.tools import TOOL_SPECS, TOOLS_BY_NAME, compact_schema
from orchestra.schemas.spec import TaskSpec

# Size of the definitions before T-045 (28 tools, 20 460 characters of compact JSON) plus the
# two batch tools may not make a turn heavier than it was. T-071 (brief item 3, which allows up
# to 1 500 more) raised it by 1 140, to 21 600, for the ``mission_doc`` and ``task_deliver``
# tools and ``routing.self_run``.
BEFORE_CHARS = 21_600


def size(obj: object) -> int:
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))


def test_compact_schema_drops_annotation_titles_but_keeps_fields_named_title() -> None:
    schema = TaskSpec.model_json_schema()
    assert schema["title"] == "TaskSpec"
    compact = compact_schema(schema)
    assert "title" not in {k for k in compact if k != "properties"}
    props: dict[str, Any] = compact["properties"]
    assert "title" in props  # the work order's own title field
    assert props["title"].get("type") == "string"
    assert compact["required"] == schema["required"]  # nothing else changes
    assert size(compact) < size(schema)
    assert TaskSpec.model_validate(  # the schema still describes what the kernel accepts
        {
            "id": "T-0001",
            "mission": "M-0001",
            "branch": "B-01",
            "title": "t",
            "kind": "explore",
            "size": "S",
            "objective": "o",
        }
    )


def test_the_task_dispatch_definition_has_no_generated_titles() -> None:
    schema = TOOLS_BY_NAME["task_dispatch"].input_schema

    def titles(node: object, *, in_props: bool = False) -> int:
        if isinstance(node, dict):
            found = 0
            for key, value in cast("dict[str, object]", node).items():
                if key == "title" and isinstance(value, str) and not in_props:
                    found += 1
                found += titles(value, in_props=key in ("properties", "$defs"))
            return found
        if isinstance(node, list):
            return sum(titles(item) for item in cast("list[object]", node))
        return 0

    assert titles(schema) == 0


def test_the_definitions_are_not_heavier_than_before_the_batch_tools() -> None:
    total = size([spec.to_mcp_tool() for spec in TOOL_SPECS])
    assert total <= BEFORE_CHARS, f"{total} characters; trim descriptions before adding more"


def test_no_tool_definition_uses_a_ref_so_nested_fields_are_plainly_visible() -> None:
    """agy gives the model each schema as a JSON file; ``routing.max_tier`` behind a ``$ref`` was
    never seen (T-050)."""
    for spec in TOOL_SPECS:
        text = json.dumps(spec.input_schema)
        assert "$ref" not in text and "$defs" not in text, spec.name
    routing = TOOLS_BY_NAME["task_dispatch"].input_schema["properties"]["routing"]
    assert routing["properties"]["max_tier"]["enum"] == ["low", "mid", "high"]
    assert routing["properties"]["pin_vendor"]["enum"] == ["claude", "codex", "agy"]
