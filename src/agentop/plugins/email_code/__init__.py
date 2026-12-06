"""Email code: sign in with a code sent to one address set up on the service.

The service mails a 6-digit code to the address in config.toml (see mail.py); the browser sends it back for an ordinary
client token through `api.sign_in`. Off by default. Routes: routes.py; design section 7.4.
"""

from __future__ import annotations

from . import mail, routes
from .codes import Codes


def register(api) -> None:
    codes = Codes()
    path = mail.config_path(api.data_dir)
    try:
        if mail.load(api.data_dir).password and mail.readable_by_others(path):
            api.log.warning("%s holds the SMTP password and others can read it: chmod 600 it", path)
    except mail.ConfigError as exc:
        api.log.warning("Not set up, so no code can be sent: %s", exc)

    send, verify = routes.handlers(api, codes)
    api.public_router.post("/send")(send)
    api.public_router.post("/verify")(verify)
    routes.add_routes(api, send, verify)
