"""/api/v3/plugin/input: `reception_model`, the tool and model reception asks (GET, POST)."""

from __future__ import annotations

import asyncio

from fastapi import HTTPException
from pydantic import BaseModel, Field

from agentop import agentclis

from . import reception


class ReceptionModel(BaseModel):
    # None for both hands the choice back to reception.
    tool: str | None = Field(None, max_length=40)
    model: str | None = Field(None, max_length=200)


def describe(saved: dict | None) -> dict:
    agent, model = reception.model(saved)
    return {
        "chosen": reception.chosen(saved),
        "tool": agent.name if agent else None,
        "model": (model or agent.ask_model) if agent else None,
        "choices": [
            {"tool": a.name, "ask_model": a.ask_model, "models": [vars(m) for m in a.listed_models()]}
            for a in agentclis.AGENTS
            if reception.can_ask(a)
        ],
    }


def add_routes(api) -> None:
    @api.routes.get("/reception_model")
    async def get_reception_model():
        return await asyncio.to_thread(lambda: describe(api.store.load()))

    @api.routes.post("/reception_model")
    async def set_reception_model(body: ReceptionModel):
        def change():
            saved = reception.set_chosen(api.store.load(), body.tool, body.model)
            api.store.save(saved)
            return describe(saved)

        try:
            return await asyncio.to_thread(change)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
