"""Transport checks for APIs that require encryption outside loopback."""
from ipaddress import ip_address

from fastapi import HTTPException
from starlette.requests import HTTPConnection, Request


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



def require_transport(request: Request) -> None:
    if not encrypted_or_loopback(request):
        raise HTTPException(403, "Bridge requires encrypted transport outside loopback")


async def read_bounded_body(request: Request, limit: int) -> bytearray:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise HTTPException(413, "Request body exceeds the size limit")
        body.extend(chunk)
    return body
