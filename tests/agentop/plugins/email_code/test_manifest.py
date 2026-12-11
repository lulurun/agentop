from agentop import plugin


def test_off_by_default(tmp_path):
    manifest = plugin.read_manifest(plugin.DEFAULT_ROOT / "email_code")
    assert manifest.default_enabled is False and manifest.ui == ("login",)
