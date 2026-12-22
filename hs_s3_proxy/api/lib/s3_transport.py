from collections.abc import AsyncIterator

import httpx
from fastapi import Response
from fastapi.responses import StreamingResponse


class BackendStreamingResponse(StreamingResponse):
    def __init__(self, response: httpx.Response, headers: dict[str, str]) -> None:
        self.upstream = response
        super().__init__(self._stream(), status_code=response.status_code, headers=headers)

    async def _stream(self) -> AsyncIterator[bytes]:
        try:
            async for chunk in self.upstream.aiter_raw():
                yield chunk
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        await self.upstream.aclose()


def _latin1_safe(value: str) -> str:
    """Preserve UTF-8 bytes when a backend echoes a non-latin-1 header value."""
    try:
        value.encode("latin-1")
        return value
    except UnicodeEncodeError:
        return value.encode("utf-8").decode("latin-1")


async def forward_request(
    client: httpx.AsyncClient, method: str, url: str, headers: dict, body: bytes,
) -> Response:
    request = client.build_request(
        method=method, url=url, headers=headers, content=body if body else None,
    )
    response = await client.send(request, follow_redirects=False, stream=True)
    exclude = {
        "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
        "te", "trailer", "transfer-encoding", "upgrade", "content-encoding", "content-length",
    }
    response_headers = {
        key: _latin1_safe(value) for key, value in response.headers.items()
        if key.lower() not in exclude
    }
    if response.status_code == 206:
        response_headers = {
            name: value for name, value in response_headers.items()
            if not name.lower().startswith("x-amz-checksum-")
        }
    if method.upper() == "HEAD":
        upstream_length = response.headers.get("content-length")
        if upstream_length is not None:
            response_headers["content-length"] = upstream_length
        await response.aclose()
        return Response(status_code=response.status_code, headers=response_headers)

    return BackendStreamingResponse(response, response_headers)
