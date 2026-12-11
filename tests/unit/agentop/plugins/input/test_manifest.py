from agentop.plugin import read_manifest
from agentop.service.v3.common.plugins import DEFAULT_ROOT


def test_on_by_default_and_fills_the_terminal_input_slot():
    manifest = read_manifest(DEFAULT_ROOT / "input")
    assert manifest.default_enabled is True
    assert manifest.ui == ("terminal-input",)
