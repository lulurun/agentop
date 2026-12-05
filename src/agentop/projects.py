"""Projects' records as dicts, for callers not yet on agentop.core.Projects."""

from agentop.core.projects import (  # noqa: F401
    CODE_DIR, COORDINATOR, CORE, DEFAULT, LAYOUT_FILE, LAYOUT_MAX_BYTES, META_DIR, RELAY, ProjectError, adopt, close,
    create, ensure_default, exists, fill_in, folder, get, has_coordinator, is_valid_name, kept, layout_path,
    list_closed, list_projects, locked, meta_dir, read_layout, root_dir, save, split_target, write_layout,
)
