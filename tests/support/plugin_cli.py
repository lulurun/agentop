from __future__ import annotations

import json
import textwrap


def write_cli_plugin(root, plugin_id, cli_py=None, init_py=None, **manifest):
    folder = root / plugin_id
    folder.mkdir(parents=True)
    fields = {"id": plugin_id, "name": plugin_id.title(), "version": "1", "plugin_api": 1, **manifest}
    lines = []
    for key, value in fields.items():
        lines.append(f"{key} = {json.dumps(value)}")
    (folder / "plugin.toml").write_text("\n".join(lines) + "\n")
    # The service's side: the CLI must never run it.
    (folder / "__init__.py").write_text(init_py or "raise RuntimeError('the CLI ran __init__.py')\n")
    if cli_py is not None:
        (folder / "cli.py").write_text(textwrap.dedent(cli_py))
    return folder
