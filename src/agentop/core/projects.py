"""Projects: every project, to list, get and create (docs/0_02_core.md)."""

from __future__ import annotations

from agentop.core import project_records
from agentop.core.models import ProjectNotFound, ProjectState
from agentop.core.project import Project
from agentop.core.project_records import CODE_DIR, CORE, DEFAULT, LAYOUT_FILE, META_DIR

_list = list


class Projects:
    DEFAULT = DEFAULT
    CORE = CORE
    META_DIR = META_DIR
    CODE_DIR = CODE_DIR
    LAYOUT_FILE = LAYOUT_FILE

    # By a project's name, whether or not it is open: its folder is kept when it closes.
    root_dir = staticmethod(project_records.root_dir)
    folder = staticmethod(project_records.folder)
    meta_dir = staticmethod(project_records.meta_dir)
    layout_path = staticmethod(project_records.layout_path)
    is_valid_name = staticmethod(project_records.is_valid_name)
    split_target = staticmethod(project_records.split_target)
    exists = staticmethod(project_records.exists)
    kept = staticmethod(project_records.kept)
    locked = staticmethod(project_records.locked)

    @staticmethod
    def list(*, owner: str | None = None, state: ProjectState = ProjectState.OPEN) -> _list[Project]:  # noqa: A003
        """Open projects, oldest first, or the closed ones of an `owner`."""
        if state is ProjectState.OPEN:
            return [Project(p["name"], p) for p in project_records.list_projects(owner)]
        if owner is None:
            raise ValueError("Closed projects are listed by owner")
        return [Project(p["name"], p, ProjectState.CLOSED) for p in project_records.list_closed(owner)]

    @staticmethod
    def find(name: str) -> Project | None:
        record = project_records.get(name)
        return Project(name, record) if record else None

    @staticmethod
    def get(name: str) -> Project:
        """An open project. Raises ProjectNotFound."""
        found = Projects.find(name)
        if found is None:
            raise ProjectNotFound(f"No project called {name}")
        return found

    @staticmethod
    def create(name: str, *, owner: str = CORE, welcome: str = "", instructions: str = "",
               settings: dict | None = None, fresh: bool = False) -> Project:
        """Make the project's folder and record, or the record only on a closed project's kept folder. Raises ProjectError."""
        return Project(name, project_records.create(name, owner, welcome, instructions, fresh=fresh, settings=settings))

    @staticmethod
    def adopt(name: str, *, owner: str, welcome: str = "", instructions: str = "") -> Project:
        """Make an existing folder a project, leaving its files alone; an open project is returned as it is."""
        return Project(name, project_records.adopt(name, owner, welcome, instructions))

    @staticmethod
    def default() -> Project:
        return Project(DEFAULT, project_records.ensure_default())
