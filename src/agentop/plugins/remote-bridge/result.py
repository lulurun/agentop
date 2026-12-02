"""Bounded result fields that may travel back to the invoking CLI."""
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints

Label = Annotated[str, StringConstraints(min_length=1, max_length=256)]


class Target(BaseModel):
    connection: Label
    project: Label | None = None
    session: Label | None = None
    name: Label | None = None


class ListedSession(BaseModel):
    project: Label
    session: Label
    name: Label


class Inventory(BaseModel):
    connections: list[Label] = Field(default_factory=list, max_length=512)
    projects: list[Label] = Field(default_factory=list, max_length=512)
    sessions: list[ListedSession] = Field(default_factory=list, max_length=1024)


Reason = Literal[
    "listed", "submitted", "dispatch_unconfirmed", "operation_unavailable", "preparation_failed",
    "ambiguous_connection", "ambiguous_target", "connection_not_found", "default_has_no_coordinator",
    "destination_signed_out", "destination_transport", "destination_unavailable", "invalid_payload",
    "no_coordinator", "project_not_found", "stale_target", "target_not_found", "target_not_writable",
    "result_too_large",
]
