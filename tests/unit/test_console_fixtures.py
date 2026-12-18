"""T-127 (W0): the frontend sample data equals what the frozen models produce, and the
samples keep the sealing promise (no text, no length, no steps while sealed)."""

import json

from console_fixtures import FIXTURE_DIR, fixtures
from orchestra.schemas.console import ConversationView


def test_the_committed_samples_match_the_models() -> None:
    expected = fixtures()
    committed = {p.name for p in FIXTURE_DIR.glob("*.json")}
    assert committed == set(expected), "regenerate with: uv run python tests/console_fixtures.py"
    for name, text in expected.items():
        assert (FIXTURE_DIR / name).read_text(encoding="utf-8") == text, name


def test_a_sealed_sample_leaks_neither_text_nor_length() -> None:
    view = ConversationView.model_validate_json(
        (FIXTURE_DIR / "conversation_view.json").read_text(encoding="utf-8")
    )
    sealed = [m for m in view.messages if m.sealed]
    assert sealed and all(m.text == "" and m.chars is None for m in sealed)
    sealed_turns = {m.turn for m in sealed}
    assert all(
        t.steps is None and t.partial_text is None for t in view.turns if t.turn in sealed_turns
    )
    raw = json.loads((FIXTURE_DIR / "conversation_view_after_reveal.json").read_text("utf-8"))
    assert raw["messages"][0]["revealed_seq"] == raw["latest_seq"]
