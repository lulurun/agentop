from __future__ import annotations

from typing import Annotated, Literal

from fastapi import Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, StringConstraints, ValidationError

from agentop.service.api.context import Ctx, Me
from agentop.service.api.transport import read_bounded_body, require_transport
from agentop.service.auth import attachment_scope

from .ingress import serve
from .protocol import MAX_FRAME, frame
from .result import Inventory, Label, Reason, Target
from .state import Bridge

Secret = Annotated[str, StringConstraints(min_length=43, max_length=43)]


class Attachment(BaseModel):
    proof: Secret


class Access(BaseModel):
    capability: Secret


class Dispatch(Access):
    target: Target | None = None


class Receipt(Dispatch):
    status: Literal["listed", "submitted", "failed", "unknown"]
    reason: Reason
    inventory: Inventory | None = None
    matches: list[Label] = Field(default_factory=list, max_length=20)


def bridge_body(model):
    async def parse(request: Request):
        raw = await read_bounded_body(request, MAX_FRAME)
        try:
            return model.model_validate_json(raw)
        except ValidationError:
            raise HTTPException(422, "Invalid bridge request") from None

    return Depends(parse)


AttachmentBody = Annotated[Attachment, bridge_body(Attachment)]
AccessBody = Annotated[Access, bridge_body(Access)]
DispatchBody = Annotated[Dispatch, bridge_body(Dispatch)]
ReceiptBody = Annotated[Receipt, bridge_body(Receipt)]


def register(api) -> None:
    api.offer_terminal_attachment()
    api.router.dependencies.append(Depends(require_transport))
    bridge = Bridge(api.managed_terminal, api.managed_session_for_terminal)

    async def ingress():
        await serve(bridge)

    api.task(ingress)

    @api.router.post("/sessions/{session}/attach")
    async def attach(session: str, ctx: Ctx, me: Me, response: Response, body: AttachmentBody):
        if ctx.tickets.consume(body.proof, attachment_scope(session), client_id=me.id) is None:
            raise HTTPException(403, "Invalid or expired terminal attachment proof")
        lease = bridge.attach(session, me.id, ctx.clients.is_active)
        response.headers["Cache-Control"] = "no-store"
        return {"capability": lease.capability}

    @api.router.post("/sessions/{session}/claim")
    async def claim(session: str, me: Me, response: Response, body: AccessBody):
        lease = bridge.authorize(session, me.id, body.capability)
        response.headers["Cache-Control"] = "no-store"
        return bridge.claim(lease)

    @api.router.post("/sessions/{session}/heartbeat")
    async def heartbeat(session: str, me: Me, body: AccessBody):
        bridge.renew(bridge.authorize(session, me.id, body.capability))
        return {"renewed": True}

    @api.router.post("/sessions/{session}/requests/{request_id}/dispatch")
    async def dispatch(session: str, request_id: str, me: Me, body: DispatchBody):
        lease = bridge.authorize(session, me.id, body.capability)
        request = bridge.advance(lease, request_id, "claimed")
        if request.discovery:
            raise HTTPException(409, "Discovery does not dispatch a prompt")
        request.target = body.target.model_dump(exclude_none=True) if body.target else None
        request.phase = "dispatching"
        return {"granted": True}

    @api.router.post("/sessions/{session}/requests/{request_id}/receipt")
    async def receipt(session: str, request_id: str, me: Me, body: ReceiptBody):
        lease = bridge.authorize(session, me.id, body.capability)
        expected = {"listed": "listed", "submitted": "submitted", "dispatch_unconfirmed": "unknown"}
        if body.status != expected.get(body.reason, "failed") or (body.inventory is not None) != (body.status == "listed"):
            raise HTTPException(400, "Invalid bridge receipt")
        phase = "dispatching" if body.status in ("submitted", "unknown") else "claimed"
        if body.status == "failed" and body.reason in ("stale_target", "destination_signed_out"):
            phase = lease.request.phase if lease.request else phase
        request = bridge.advance(lease, request_id, phase)
        if body.status == "listed" and not request.discovery:
            raise HTTPException(409, "This request is not discovery")
        details = body.model_dump(exclude={"capability", "status", "reason"}, exclude_none=True)
        if not body.matches:
            details.pop("matches")
        if request.target:
            details["target"] = request.target
        if len(frame(details)) > MAX_FRAME - 1024:
            bridge.finish(lease, "result_too_large", "failed")
        else:
            bridge.finish(lease, body.reason, body.status, details)
        return {"recorded": True}

    @api.router.post("/sessions/{session}/release")
    async def release(session: str, me: Me, body: AccessBody):
        lease = bridge.authorize(session, me.id, body.capability)
        bridge.drop(lease, "client_disconnected")
        return {"released": True}
