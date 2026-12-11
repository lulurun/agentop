from agentop.service.v3.common.stream import SessionStream

TOKEN = "test-token"


AUTH = {"Authorization": f"Bearer {TOKEN}"}


class QuietStream(SessionStream):
    """A stream with no scanning: tests set the session list themselves."""

    async def startup(self):
        pass

    async def shutdown(self):
        pass

    async def refresh(self, with_meta=False):
        pass

    def set_rows(self, rows: dict) -> None:
        self._publish_changes(rows, include_volatile=True)
        old, self._sessions = self._sessions, rows
        self._notify_listeners(old, rows)
