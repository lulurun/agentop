"""Transport checks for APIs that require encryption outside loopback."""
from ipaddress import ip_address

from starlette.requests import HTTPConnection


def encrypted_or_loopback(connection: HTTPConnection) -> bool:
    if connection.url.scheme in {"https", "wss"}:
        return True
    if connection.url.scheme not in {"http", "ws"} or connection.client is None:
        return False
    try:
        host = connection.url.hostname
        return ip_address(connection.client.host).is_loopback and (
            host == "localhost" or ip_address(host).is_loopback
        )
    except ValueError:
        return False
