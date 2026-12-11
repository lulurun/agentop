import json

import pytest

from agentop.core import Projects  # noqa: E402

pytest.importorskip("agentop.plugins.dialogue")


def seed_dialogue(name="debate_topic_abc12345", status="completed", session_a="diaabc12a-1", session_b="diaabc12b-1"):
    directory = Projects.folder(name)
    directory.mkdir(parents=True)
    Projects.adopt(name, owner="dialogue")
    (directory / "meta.json").write_text(
        json.dumps(
            {
                "id": name.rsplit("_", 1)[-1],
                "session_a": session_a,
                "session_b": session_b,
                "agent_a": "claude",
                "agent_b": "codex",
                "max_turns": 10,
                "start_time": "2026-11-01T00:00:00+00:00",
                "status": status,
                "scenario_name": "_".join(name.split("_")[:-2]),
                "brief_name": name.split("_")[-2],
            }
        )
    )
    (directory / "brief.md").write_text("The brief.")
    (directory / "progress.md").write_text("Agreed on a plan.")
    return directory
