"""Request and response models for /api/v2. The web client is generated from these."""

from __future__ import annotations

from typing import Annotated, Literal, Union

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    model_validator,
)

from agentop.prompt import MAX_CHARS


class Health(BaseModel):
    """Only whether the service is up. It needs no token, so it says nothing else."""

    status: str


class ServiceInfo(BaseModel):
    version: str
    api_version: int = Field(description="Revision of /api/v2. A client built for a lower one should be updated")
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


class PluginInfo(BaseModel):
    id: str
    name: str
    version: str
    description: str
    state: Literal["enabled", "disabled", "failed", "incompatible"]
    error: str | None
    ui: list[str] = Field(description="The UI slots the plugin fills")


class PatchPlugin(BaseModel):
    enabled: bool


class Accepted(BaseModel):
    status: str


class UpdateRun(BaseModel):
    """The latest update, as update.sh reports it."""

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


class HistoryItem(BaseModel):
    """A past session agentop started, still resumable."""

    id: str = Field(description="Its record in the registry: the agentop session it was last")
    project: str = "default"
    tool: str
    session_id: str = Field(description="The agent tool's own ID for it")
    name: str
    title: str | None = None
    description: str = ""
    cwd: str
    created_at: float | None = None
    ended_at: float | None = None
    last_active: float = Field(description="When the tool last wrote its transcript")


class HistoryListing(BaseModel):
    items: list[HistoryItem]
    window_seconds: float = Field(description="Only sessions used this recently are listed")
    active: int = Field(description="Sessions agentop runs now, not counting a plugin's own")
    max_active: int = Field(description="How many may be active at once; resuming waits for one to close")


class HistoryStats(BaseModel):
    """What a past session's transcript holds."""

    prompts: int = Field(description="What the user typed, in the main conversation (not a subagent's)")
    replies: int = Field(description="The agent's text replies in the main conversation")
    token_usage: TokenUsage | None = Field(None, description="Summed over every file, subagents included; None if the tool records none")
    files: int = Field(description="Transcript files: the conversation log and what the tool keeps beside it")
    bytes: int = Field(description="Their size on disk")
    truncated: bool = Field(description="More files than the listing limit; only those counted")
    archived: bool = Field(description="The tool deleted its own files; these are the Memory archive's copy")


class ConversationMessage(BaseModel):
    role: Literal["user", "assistant"]
    text: str
    at: float | None = Field(None, description="Seconds since the epoch, where the tool records it")


class HistoryConversation(BaseModel):
    """A past session's prompts and replies, oldest first. Not a subagent's."""

    total: int = Field(description="Messages in the whole conversation; only the latest are sent")
    messages: list[ConversationMessage]


class ToolInfo(BaseModel):
    name: str
    installed: bool
    supports_resume: bool


class DirListing(BaseModel):
    path: str
    parent: str | None
    dirs: list[str]


class FileEntry(BaseModel):
    name: str
    path: str
    is_dir: bool
    is_link: bool


class FileListing(BaseModel):
    root: str
    path: str
    entries: list[FileEntry]
    truncated: bool


class ChangedFile(BaseModel):
    path: str
    status: str


class GitChanges(BaseModel):
    is_repo: bool
    branch: str | None
    ahead: int
    behind: int
    files: list[ChangedFile]
    truncated: bool
    # The directory's path inside the repository, ending in "/", or "" at its top.
    prefix: str = ""


class TranscriptFile(BaseModel):
    path: str
    size: int
    modified: float


class TranscriptListing(BaseModel):
    root: str | None
    files: list[TranscriptFile]
    truncated: bool
    # The tool deleted its own files; these are the Memory archive's copy.
    archived: bool = False


class TmuxInfo(BaseModel):
    session: str
    clients: int


class TokenUsage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0


class SessionModel(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    display_name: str
    description: str
    tool: str | None
    status: Literal["starting", "running", "exited", "failed"]
    step: Literal["creating", "launching", "waiting", "confirming"] | None
    error: str | None
    managed: bool
    # The project a session agentop started is in; None for one started elsewhere.
    project: str | None = None
    # Set by the plugin that started it: a dialogue's agents are watched only, and don't count towards the limit.
    readonly: bool = False
    human_input: Literal["normal", "guarded", "locked"] = "normal"
    human_input_notice: str = ""
    counted: bool = True
    attachable: bool
    cwd: str
    created_at: float | None
    pid: int | None
    runtime_seconds: int | None
    memory_mb: float | None
    tmux: TmuxInfo | None
    ai_title: str | None = None
    session_id: str | None = None
    token_usage: TokenUsage | None = None
    bridge_url: str | None = None


class ProjectModel(BaseModel):
    name: str
    owner: str | None = None
    folder: str
    created_at: float | None = None


_Id = Annotated[str, Field(min_length=1, max_length=200)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SessionTabContent(_Strict):
    kind: Literal["session"]
    sessionId: _Id


class FileRefModel(_Strict):
    sessionId: _Id
    source: Literal["workdir", "memory", "transcript", "project"]
    path: str = Field(max_length=4096)
    view: Literal["diff"] | None = None
    repo: str | None = Field(None, max_length=4096)
    stage: Literal["staged", "unstaged", "untracked"] | None = None
    oldPath: str | None = Field(None, max_length=4096)


class FileTabContent(_Strict):
    kind: Literal["file"]
    file: FileRefModel


class PlainTabContent(_Strict):
    kind: Literal["status", "start"]


class PastTabContent(_Strict):
    kind: Literal["past"]
    historyId: _Id


class PluginTabContent(_Strict):
    kind: Literal["plugin"]
    plugin: _Id
    view: _Id
    key: str | None = Field(None, max_length=4096)


class LayoutTab(_Strict):
    id: Annotated[str, Field(min_length=1, max_length=64)]
    content: Annotated[
        Union[SessionTabContent, FileTabContent, PlainTabContent, PastTabContent, PluginTabContent],
        Field(discriminator="kind"),
    ]


class LayoutArea(_Strict):
    open: StrictBool
    tabs: list[LayoutTab] = Field(default_factory=list, max_length=64)
    active: str | None = None

    @model_validator(mode="after")
    def _active_is_a_tab(self):
        if self.active is not None and all(t.id != self.active for t in self.tabs):
            raise ValueError("active is not one of the area's tabs")
        return self


class LayoutPanel(_Strict):
    open: StrictBool
    width: Annotated[StrictInt, Field(ge=120, le=2000)] | None = None


class MidPanel(_Strict):
    left: LayoutArea
    right: LayoutArea
    split: Annotated[float, Field(ge=0.05, le=0.95)] | None = None


class ProjectLayout(_Strict):
    """A project's layout in the app, `.project/layout.json` (docs/0_10_ui.md, Project layouts)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    version: Literal[1]
    left_panel: LayoutPanel = Field(alias="left-panel")
    mid_panel: MidPanel = Field(alias="mid-panel")
    right_panel: LayoutPanel = Field(alias="right-panel")
    focused: Literal["left", "right"]

    @model_validator(mode="after")
    def _tab_ids_are_unique(self):
        ids = [t.id for area in (self.mid_panel.left, self.mid_panel.right) for t in area.tabs]
        if len(ids) != len(set(ids)):
            raise ValueError("tab ids must be unique")
        return self


class ResumeRef(BaseModel):
    session_id: str


class CreateSession(BaseModel):
    tool: str
    cwd: str = Field(min_length=1)
    name: str | None = None
    resume: ResumeRef | None = None
    project: str | None = None


class SendPrompt(BaseModel):
    target: str = Field(min_length=1)
    text: str = Field(min_length=1, max_length=MAX_CHARS)
    project: str | None = None


class SentPrompt(BaseModel):
    name: str
    tmux: str


class PatchSession(BaseModel):
    display_name: str | None = Field(default=None, max_length=64)
    description: str | None = Field(default=None, max_length=500)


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


class ClientToken(BaseModel):
    client_id: str
    token: str
    # Seconds until this token stops working, unless renewed.
    expires_in: int
    # The service's lifetime for a token. The app renews once a token is a twelfth of this old.
    ttl: int


class ClientInfo(BaseModel):
    id: str
    name: str
    created_at: float
    last_seen: float
    expires_at: float
    ends_at: float | None
    # The client making this request.
    current: bool


class StartProbe(BaseModel):
    prompt: str = Field(min_length=1, max_length=100_000)


class StartDecision(BaseModel):
    id: str
    title: str
    name: str
    kind: str
    tier: str
    tool: str | None
    # Whether the prompt named the tool (or a model of it), rather than the probe picking it.
    tool_named: bool = False
    model: str | None
    cwd: str | None
    cwd_sure: bool
    reason: str
    # The first prompt for the session: the prompt less what asked for the session; "" for none.
    task: str
    why: str
    candidates: list[str]
    by: str | None = None
    error: str | None = None
    ms: int


class StartLaunch(BaseModel):
    # "" starts the session with no first prompt.
    prompt: str = Field(default="", max_length=100_000)
    tool: str
    cwd: str = Field(min_length=1)
    name: str = Field(min_length=1)
    title: str = ""
    model: str | None = None
    probe: str | None = None
    # What the owner changed of the probe's choice, for the record: tool, model, name, cwd, prompt.
    changed: list[str] = []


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
    can_probe: bool
    ask_model: str | None
    models: list[StartModel]
    # Shown only: it doesn't pick the tool or model for Sessions.
    quota: list[QuotaWindowModel] | None
    discovery: CliDiscovery | None = None


class StartSettings(BaseModel):
    probe_tool: str
    probe_model: str | None
    # A tool's model when the prompt names none; null or absent runs the tool's own default.
    default_models: dict[str, str | None]
    idle_hours: float


class StartSettingsPatch(BaseModel):
    probe_tool: str | None = None
    probe_model: str | None = None
    # Merged per tool.
    default_models: dict[str, str | None] | None = None
    idle_hours: float | None = None


class StartRecent(BaseModel):
    session: str
    title: str
    tool: str | None
    model: str | None
    cwd: str | None
    at: float | None
    closed_why: str | None


# ---------------------------------------------------------------------- /core: the core operations, as the CLI's --json


class CoreProject(BaseModel):
    name: str
    owner: str
    dir: str
    created_at: float | None
    welcome: str
    instructions: str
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
    prompt: str | None = Field(default=None, max_length=MAX_CHARS)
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
    prompt: str = Field(min_length=1, max_length=MAX_CHARS)
    sender: str | None = None


class CoreSent(BaseModel):
    id: str
    project: str
    display_name: str
