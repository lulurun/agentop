"""Print the /api/v3 schema. The web client's types are generated from it (`npm run gen:api` in ui/)."""

from __future__ import annotations

import json

from agentop.api import create_api

from .common.context import Context
from .common.instance import Config, Identity, Instance
from .common.stream import SessionStream


def schema() -> dict:
    return create_api(Context(Instance(Config(), Identity("", "", "")), SessionStream())).openapi()


def render() -> str:
    return json.dumps(schema(), indent=2, sort_keys=True) + "\n"


if __name__ == "__main__":
    print(render(), end="")
