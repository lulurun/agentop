"""Request and response models for /api/v3."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from agentop.core import PROMPT_MAX_CHARS


class Health(BaseModel):
    """Only whether the service is up. It needs no token, so it says nothing else."""

    status: str


class ServiceInfo(BaseModel):
    version: str
    api_version: int = Field(description="The API's revision. A client built for a lower one should be updated")
    name: str
    commit: str | None = Field(description="The commit this process started from")
    ref: str | None = Field(None, description="The tag or branch this process started from, as `main` or `v2.7.0`")
    checkout_commit: str | None = Field(
        None, description="The commit checked out now. When it differs from commit, a restart runs it"
    )
    uptime_seconds: int
    # When this process started serving. A restart changes it, even one that keeps the PID.
    started_at: float | None = None
    pid: int
    tmux_version: str | None
    manager: str
    capabilities: dict[str, bool]
    install_kind: str
    tls: bool
    plugins: int = Field(description="How many plugins the service found, in any state")
    ui_build: str | None = Field(
        None, description="The entry script of the app the service serves now. A page with another one is out of date"
    )


class Accepted(BaseModel):
    status: str


class UpdateRun(BaseModel):
    """The latest update, as scripts/self-update.sh reports it."""

    state: Literal["running", "done", "failed", "rolled_back", "rollback_failed"]
    step: str | None = None
    message: str | None = None
    from_commit: str | None = None
    to_commit: str | None = None
    updated_at: int | None = None


class UpdateInfo(BaseModel):
    current: str | None
    # The release tag when following releases; else the branch's newest commit.
    upstream: str | None
    behind: int | None
    check_error: str | None
    update_from: Literal["main", "release"] = "main"
    running: bool
    last_run: UpdateRun | None


class VersionInfo(BaseModel):
    """What the service runs and what Update would bring, in one form: X.Y.Z following releases, else a commit."""

    update_from: Literal["main", "release"]
    current: str | None
    latest: str | None = Field(description="Equal to current when nothing is newer")
    ui_build: str | None = Field(description="The entry script of the app the service serves now")
    checked_at: float
    check_error: str | None


class ToolInfo(BaseModel):
    name: str
    installed: bool
    supports_resume: bool


class StartModel(BaseModel):
    label: str
    id: str
    tier: str
    aliases: list[str] = []
    description: str = ""


class QuotaWindowModel(BaseModel):
    name: str
    used_percent: float
    resets_at: float | None = None


class CliDiscovery(BaseModel):
    """Where a tool's models come from: `source` is "builtin" when the tool's own list isn't known."""

    status: str | None
    source: str | None
    installed: bool | None
    version: str | None
    queried_at: float | None
    ok_at: float | None
    # A failed refresh kept the models the last good one found.
    stale: bool
    error: str | None
    # The model the tool starts with when given none, when the tool says.
    default_model: str | None


class StartTool(BaseModel):
    name: str
    installed: bool
    models: list[StartModel]
    # Shown only: it doesn't pick the tool or model for Sessions.
    quota: list[QuotaWindowModel] | None
    discovery: CliDiscovery | None = None


class TicketRequest(BaseModel):
    purpose: Literal["events", "terminal"]
    session_id: str | None = None


class Ticket(BaseModel):
    ticket: str
    expires_in: int


class AddClient(BaseModel):
    name: str = Field(default="Client", min_length=1, max_length=80)
    # Shorter than the service's own lifetime, for a client that needs only a moment (the CLI).
    ttl_seconds: int | None = Field(default=None, ge=1)


class LoginMethod(BaseModel):
    # "token" for the service token, else the id of the plugin that offers it.
    id: str
    name: str


class ClientInfo(BaseModel):
    id: str
    name: str
    created_at: float
    last_seen: float
    expires_at: float
    ends_at: float | None
    # The client making this request.
    current: bool


class ClientToken(BaseModel):
    client_id: str
    token: str
    # Seconds until this token stops working, unless renewed.
    expires_in: int
    # The service's lifetime for a token. The app renews once a token is a twelfth of this old.
    ttl: int


class CoreProject(BaseModel):
    name: str
    owner: str
    dir: str
    created_at: float | None
    settings: dict
    state: Literal["OPEN", "CLOSED"]


class CoreClosedProject(CoreProject):
    stopped: list[str]


class CoreCreateProject(BaseModel):
    name: str = Field(min_length=1)


class CoreSession(BaseModel):
    id: str
    project: str
    display_name: str
    description: str
    tool: str
    model: str | None
    work_dir: str
    tmux: str
    pid: int | None
    created_at: float | None
    started_at: float | None
    readonly: bool
    counted: bool
    conversation_id: str | None


class CoreStartSession(BaseModel):
    tool: str = Field(min_length=1)
    name: str = Field(min_length=1)
    work_dir: str | None = None
    model: str | None = None
    prompt: str | None = Field(default=None, max_length=PROMPT_MAX_CHARS)
    remote_control: bool = True


class CoreSessionState(BaseModel):
    id: str
    state: Literal["IDLE", "NON_IDLE"]
    since: float
    source: str
    detail: str


class CoreCleared(BaseModel):
    id: str
    old_conversation_id: str | None
    new_conversation_id: str | None


class CoreStopped(BaseModel):
    id: str
    detached: bool
    sent_exit: bool | None = None
    exited: bool | None = None
    forced: bool | None = None
    tmux_killed: bool | None = None


class CoreSendPrompt(BaseModel):
    prompt: str = Field(min_length=1, max_length=PROMPT_MAX_CHARS)
    sender: str | None = None


class CoreSent(BaseModel):
    id: str
    project: str
    display_name: str


class CoreRenameSession(BaseModel):
    name: str = Field(min_length=1)


class CorePastSession(BaseModel):
    id: str
    project: str
    tool: str
    conversation_id: str
    work_dir: str
    display_name: str
    description: str
    title: str | None
    started_at: float | None
    ended_at: float | None
    last_active: float | None


class CorePastPage(BaseModel):
    items: list[CorePastSession]
    next_cursor: str | None = Field(description="Pass it as `cursor` for the next page; null on the last one")


class CorePastName(BaseModel):
    id: str
    name: str
    cwd: str


class CorePastSessionDetail(CorePastSession):
    stats: dict = Field(description="What its transcript holds: prompts, replies, token usage, size on disk")


class CoreMessage(BaseModel):
    role: str
    text: str
    at: float | None


class CorePastConversation(BaseModel):
    id: str
    total: int = Field(description="How many messages it has; `messages` holds the last of them")
    messages: list[CoreMessage]


class CoreResumePastSession(BaseModel):
    name: str | None = Field(default=None, description="Its name; by default the old one, or a free variant")


class CoreDeletedPastSession(BaseModel):
    id: str
    project: str
    display_name: str
    conversation_id: str
