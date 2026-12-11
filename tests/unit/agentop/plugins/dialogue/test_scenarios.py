import pytest

pytest.importorskip("agentop.plugins.dialogue")


def test_placeholders_and_fill():
    from agentop.plugins.dialogue import scenarios

    text = "# {title}\n{goal} for {name_a}, {goal} again. {not-a-field}"
    assert scenarios.placeholders(text) == ["title", "goal"]
    # A value is never read as a placeholder itself.
    filled = scenarios.fill(text, {"title": "T", "goal": "{title}"}, {"name_a": "PM"})
    assert filled == "# T\n{title} for PM, {title} again. {not-a-field}"
