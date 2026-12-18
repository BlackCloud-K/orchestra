from effects_support import runnable
from orchestra.kernel.context import render_context
from orchestra.schemas.spec import DecisionRef, TaskInputs

from support import report


def test_context_carries_decision_files_and_upstream_order() -> None:
    spec = runnable("T-0001").model_copy(
        update={
            "from_decision": DecisionRef(id="D-0001", version=2),
            "inputs": TaskInputs(files=("reader.py",), upstream=("T-0003", "T-0002")),
        }
    )
    context = render_context(spec, {"T-0002": report("T-0002"), "T-0003": report("T-0003")})
    assert "Source decision D-0001 v2" in context
    assert "- reader.py" in context
    assert context.index("### T-0003") < context.index("### T-0002")
    assert context.count("- None reported.") == 2
