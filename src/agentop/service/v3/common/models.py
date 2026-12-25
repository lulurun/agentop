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


class Timing(BaseModel):
    """Durations, in ms. A percentile is the upper bound of the bucket it falls in, from `samples` samples."""

    samples: int
    mean_ms: float | None = Field(description="null, as the percentiles are, when there are no samples yet")
    p50_ms: float | None
    p95_ms: float | None
    p99_ms: float | None
    max_ms: float | None
    total_ms: float
    buckets: list[int] = Field(description="Samples per bucket of limits.bucket_bounds_ms, then those longer than all of them")


class DiagnosedService(BaseModel):
    version: str
    commit: str | None
    api_version: int
    python: str
    platform: str = Field(description="Python's sys.platform, such as linux or darwin")


class DiagnosedProcess(BaseModel):
    cpu_seconds: float = Field(description="CPU time, user and system, since started_at")
    memory_bytes: int | None = Field(description="Resident memory")
    threads: int | None
    open_files: int | None = Field(description="Open file descriptors, sockets included")
    open_files_limit: int | None
    shared_thread_wait_ms: float | None = Field(
        description="How long this answer's own blocking work waited for one of the threads all such work shares")


class DiagnosedTmux(BaseModel):
    """tmux's own processes, apart from the service's. The server is every session's, and outlives the service."""

    server_memory_bytes: int | None = Field(description="Resident memory")
    server_cpu_seconds: float | None = Field(description="CPU time since the tmux server started, not the service")
    clients: int = Field(description="The tmux clients behind this service's open terminals")
    clients_memory_bytes: int | None = Field(description="Their resident memory together; pages they share count in each")


class DiagnosedRoute(Timing):
    """From the request's arrival to the end of its answer, before that is sent. Sockets are not in here."""

    method: str | None = Field(description="null for a group of requests, such as (unmatched)")
    route: str = Field(description="The route's template under /api/v3, never the path asked for, or a group in parentheses")
    refused: int = Field(description="Answered 4xx")
    failed: int = Field(description="Answered 5xx")
    unanswered: int = Field(description="Ended with no answer")


class DiagnosedRequests(BaseModel):
    in_flight: int = Field(description="Requests being answered now, this one included")
    routes: list[DiagnosedRoute] = Field(description="Those asked for since started_at, most time spent first")


class DiagnosedTerminals(BaseModel):
    open: int
    paused: int = Field(description="Open ones whose client asked for a pause, as nothing shows them")
    read_only: int = Field(description="Open ones that only watch")
    opened: int = Field(description="All since started_at")
    sent_bytes: int = Field(description="Terminal output sent to clients since started_at, by all")
    received_bytes: int = Field(description="Input typed into sessions from clients since started_at, by all")


class DiagnosedEvents(BaseModel):
    open: int = Field(description="Open events sockets")
    longest_queue: int = Field(description="The most events waiting for one client; at 256 it gets a snapshot instead")


class DiagnosedListings(BaseModel):
    running: int = Field(description="Past-session listings running now, in threads of their own")
    queued: int


class DiagnosedPass(Timing):
    name: str
    failed: int
    running: int
    last_ms: float | None
    last_at: float | None = Field(description="When the last one ended, epoch seconds")


class SlowOperation(BaseModel):
    kind: Literal["request", "pass", "loop_delay"]
    name: str
    ended_at: float = Field(description="Epoch seconds")
    ms: float


class DiagnosticLimits(BaseModel):
    bucket_bounds_ms: list[float]
    routes: int = Field(description="Routes kept apart; any further ones share a group")
    slow: int
    slow_per_name: int
    slow_ms: dict[str, float] = Field(description="From how long each kind is listed as slow")


class Unavailable(BaseModel):
    metric: str
    reason: str


class DiagnosticsReport(BaseModel):
    """What the service measured of itself since it started. In memory only: a restart begins again."""

    format: int = Field(description="Grows only if a field changes meaning; new fields don't change it")
    taken_at: float = Field(description="Epoch seconds")
    started_at: float = Field(description="Epoch seconds. Another value means the service restarted and every count began again")
    uptime_seconds: float
    service: DiagnosedService
    process: DiagnosedProcess
    tmux: DiagnosedTmux
    requests: DiagnosedRequests
    loop_delay: Timing = Field(description="How late the event loop woke a timer")
    terminals: DiagnosedTerminals
    events: DiagnosedEvents
    listings: DiagnosedListings
    passes: list[DiagnosedPass]
    slow: list[SlowOperation] = Field(description="The latest slow ones, newest first")
    limits: DiagnosticLimits
    unavailable: list[Unavailable] = Field(description="Each number that is null because it couldn't be read, and why")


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
