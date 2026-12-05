"""Closed legacy Projects converted in place to Project Relay."""

import json

from agentop import jsonfile, projects
from agentop.core import records as registry
from agentop.plugins.projects import pursuit, track
from agentop.results import OpsError
from agentop.core.tmux import Session

from . import relay


def closed_projects() -> list[dict]:
    return sorted(relay.list_projects(closed=True) + projects.list_closed("projects"), key=lambda p: p["name"])


def _instructions(name: str) -> str:
    return f"""# Project Relay: {name}

This project uses Project Relay. Paxton discusses requirements and plans with the owner;
Fox executes only after Paxton starts an explicitly approved run. Use `agentop project-relay`
commands for planning, execution, reports and checkpoints.

## Preserved project context

Read `.project/legacy-projects/AGENTS.md` and `.project/legacy-projects/CLAUDE.md`
when present for the owner's project-specific requirements and constraints. Their legacy
Coordinator identity, commands, skill and yield rules are superseded by Project Relay.
The original Coordinator conversation remains in the project's session history.

Keep source repositories under `code/`. Preserve existing briefs, requirements, notes,
results and `track/`. Treat legacy track generations as historical evidence. Paxton must
review that context with the owner before publishing a new Relay plan. Migration grants
no approval to execute unfinished legacy work. Agentop manages `.project/` records.
"""


def migrate(name: str, selections: dict) -> dict:
    """Convert a closed Projects folder, or retry starting Paxton after a completed conversion."""
    if name == projects.DEFAULT or not projects.is_valid_name(name) or not projects.meta_dir(name).is_dir():
        raise relay.Conflict("No such closed Projects project")
    settings = {role: relay.pair(**selections[role]) for role in relay.ROLE_NAMES}
    with relay.locked(name):
        with pursuit._locked(name), projects.locked():
            project = projects.get(name)
            if project is not None:
                if project.get("owner") != projects.RELAY or project.get("migration", {}).get("from") != "projects":
                    raise relay.Conflict("Only closed Projects projects can be migrated")
                if project.get("settings") != settings:
                    raise relay.Conflict("This project was migrated with different tool/model selections")
                data = relay.state(name)
                if data["run_state"] == "closed":
                    raise relay.Conflict("This project is already migrated; use Reopen")
            else:
                source = next((p for p in projects.list_closed("projects") if p["name"] == name), None)
                if source is None:
                    raise relay.Conflict("No such closed Projects project")
                if any(t["status"] == "open" for t in pursuit.load_tasks(name, strict=True)):
                    raise relay.Conflict("Resolve the legacy project's open tasks before migrating")
                live = Session.list_all()
                if live is None:
                    raise OpsError("Could not check tmux sessions; retry once tmux is available")
                try:
                    records = registry._parse(registry.registry_path(name).read_text())["sessions"]
                except FileNotFoundError:
                    records = {}
                if any(row.get("managed") and session in live for session, row in records.items()):
                    raise relay.Conflict("Stop the legacy project's running sessions before migrating")
                meta = projects.meta_dir(name)
                data = relay.state(name)
                if (meta / "relay.json").exists() and data.get("migration", {}).get("from") != "projects":
                    raise relay.Conflict("The legacy folder already contains unrelated Relay state")
                backup = meta / "legacy-projects"
                backup.mkdir(exist_ok=True)
                if not (backup / "project.json").exists():
                    jsonfile.write_json_atomic(backup / "project.json", source)
                # A close record keeps pre-record folders discoverable if conversion is interrupted.
                if not (meta / "closed.json").exists():
                    jsonfile.write_json_atomic(meta / "closed.json", source)
                for filename in ("AGENTS.md", "CLAUDE.md", "COORDINATOR_SKILL.md"):
                    original = projects.folder(name) / filename
                    saved = backup / filename
                    if original.exists() and not saved.exists():
                        saved.write_bytes(original.read_bytes())
                layout_path = projects.layout_path(name)
                if layout_path.exists():
                    saved_layout = backup / "layout.json"
                    if not saved_layout.exists():
                        saved_layout.write_bytes(layout_path.read_bytes())
                    try:
                        layout = json.loads(saved_layout.read_text())
                    except ValueError:
                        layout = None
                    if isinstance(layout, dict):
                        middle = layout.get("mid-panel", {})
                        for area in ("left", "right"):
                            group = middle.get(area, {}) if isinstance(middle, dict) else {}
                            tabs = group.get("tabs", []) if isinstance(group, dict) else []
                            for tab in tabs if isinstance(tabs, list) else []:
                                content = tab.get("content") if isinstance(tab, dict) else None
                                if isinstance(content, dict) and content.get("kind") == "plugin" and content.get("plugin") == "projects":
                                    content["plugin"] = projects.RELAY
                        jsonfile.write_json_atomic(layout_path, layout)
                migration = {"from": "projects", "legacy_generation": track.generation(name)}
                data.update(migration=migration, initial_generation=migration["legacy_generation"] + 1)
                relay.save(name, data)
                (projects.folder(name) / "AGENTS.md").write_text(_instructions(name))
                (projects.folder(name) / "CLAUDE.md").write_text("@AGENTS.md\n")
                track.reopen(name, "the owner, migrating to Project Relay")
                record = {**source, "owner": projects.RELAY, "settings": settings, "migration": migration,
                          "welcome": "", "instructions": ""}
                jsonfile.write_json_atomic(meta / "project.json", record)
                project = projects.get(name)
        paxton = relay.ensure_role(project, data, "paxton")
    return {"project": name, "folder": project["folder"], "selections": settings, "paxton_session": paxton["session"]}
