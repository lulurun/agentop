"""What Relay refuses with. Every command, route and check raises these same two classes, or one made from them."""


class Conflict(ValueError):
    pass


class UnsupportedState(Conflict):
    pass
