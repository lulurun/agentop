"""The retired Remote Bridge has no plugin left."""


def test_old_bridge_plugin_is_absent():
    from agentop import plugin_manifest

    assert not (plugin_manifest.DEFAULT_ROOT / "remote-bridge" / "plugin.toml").exists()
