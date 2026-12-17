import hashlib
import hmac
import json
import runpy
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, Response
from httpx import ASGITransport, AsyncClient

from api.routes import external
from api.lib.s3_proxy import S3ProxyClient


OWNED = "a" * 32
PRIVATE = "b" * 32
AUTHORIZATION = (
    "AWS4-HMAC-SHA256 Credential=test/20260101/auto/s3/aws4_request, "
    "SignedHeaders=host, Signature=test"
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario,expected",
    [("valid", 200), ("multipart", 200), ("no_trailer", 200), ("old_auth", 403),
     ("invalid_signature", 403), ("missing_chunk_signature", 400), ("truncated", 400),
     ("missing_trailer_signature", 400)],
)
async def test_verified_signed_trailer_upload_reaches_backend(monkeypatch, scenario, expected):
    monkeypatch.setenv("S3_ZONE_CONFIG", json.dumps({
        "test": {"bucket_name": "resource", "aws_s3_endpoint_url": "http://backend"}
    }))
    proxy = S3ProxyClient()
    monkeypatch.setattr(external, "s3_proxy", proxy)
    verification_calls = []

    def verify(**kwargs):
        verification_calls.append(kwargs)
        if scenario == "old_auth":
            return {"allow": True, "user_id": 1}
        if scenario == "invalid_signature":
            return {"allow": False, "reason": "invalid_signature"}
        return {"allow": True, "user_id": 1, "streaming_verified": True}

    monkeypatch.setattr(external, "verify_signature_sync", verify)
    monkeypatch.setattr(external, "check_s3_authorization", lambda **kwargs: True)

    async def post_event(**kwargs):
        pass

    monkeypatch.setattr(external, "post_s3_event", post_event)
    forwarded = []

    class EmptyStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b""

    async def send(request, **kwargs):
        forwarded.append(request)
        return httpx.Response(200, request=request, stream=EmptyStream())

    monkeypatch.setattr(proxy._client, "send", send)
    app = FastAPI()
    app.include_router(external.router)
    app.state.mutation_event_limiter = None
    signature = "0" * 64
    body = (
        f"4;chunk-signature={signature}\r\nabcd\r\n"
        f"0;chunk-signature={signature}\r\n"
        f"x-amz-checksum-crc32:7YLNEQ==\r\n"
        f"x-amz-trailer-signature:{signature}\r\n\r\n"
    ).encode()
    payload_hash = "STREAMING-AWS4-HMAC-SHA256-PAYLOAD-TRAILER"
    if scenario == "no_trailer":
        body = f"4;chunk-signature={signature}\r\nabcd\r\n0;chunk-signature={signature}\r\n\r\n".encode()
        payload_hash = "STREAMING-AWS4-HMAC-SHA256-PAYLOAD"
    elif scenario == "missing_chunk_signature":
        body = body.replace(f"0;chunk-signature={signature}".encode(), b"0")
    elif scenario == "missing_trailer_signature":
        body = body.replace(f"x-amz-trailer-signature:{signature}\r\n".encode(), b"")
    elif scenario == "truncated":
        body = body[:-2]
    headers = {
        "Authorization": AUTHORIZATION,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": "20260101T000000Z",
        "content-encoding": "aws-chunked",
        "x-amz-decoded-content-length": "4",
    }
    if scenario != "no_trailer":
        headers["x-amz-trailer"] = "x-amz-checksum-crc32"
    path = f"/resource/{OWNED}/data/contents/signed.txt"
    if scenario == "multipart":
        path += "?partNumber=1&uploadId=example"
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.put(path, headers=headers, content=body)
        assert response.status_code == expected
        if verification_calls:
            chunks = verification_calls[0]["streaming"]["chunks"]
            assert [chunk["hash"] for chunk in chunks] == [
                hashlib.sha256(b"abcd").hexdigest(), hashlib.sha256(b"").hexdigest(),
            ]
        if expected == 200:
            assert forwarded[0].content == b"abcd"
            if scenario != "no_trailer":
                assert forwarded[0].headers["x-amz-checksum-crc32"] == "7YLNEQ=="
        else:
            assert not forwarded
    finally:
        await proxy.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "endpoint,mutation,status",
    [("http://backend", None, 200), ("https://storage.googleapis.com", None, 200),
     ("http://backend", "data", 403), ("http://backend", "chunk_signature", 403),
     ("http://backend", "terminal_signature", 403), ("http://backend", "trailer", 403),
     ("http://backend", "trailer_signature", 403)],
)
async def test_signed_trailer_verified_before_forwarding(monkeypatch, endpoint, mutation, status):
    verifier = runpy.run_path(str(Path(__file__).resolve().parents[2] / "hs_s3_auth/api/sigv4.py"))
    secret = "example-test-secret"
    path = f"/resource/{OWNED}/data/contents/signed.txt"
    timestamp = "20260101T000000Z"
    scope = "20260101/auto/s3/aws4_request"
    payload_hash = "STREAMING-AWS4-HMAC-SHA256-PAYLOAD-TRAILER"
    canonical = f"PUT\n{path}\n\nhost:test\nx-amz-date:{timestamp}\n\nhost;x-amz-date\n{payload_hash}"
    seed_message = f"AWS4-HMAC-SHA256\n{timestamp}\n{scope}\n{hashlib.sha256(canonical.encode()).hexdigest()}"
    key = ("AWS4" + secret).encode()
    for part in ("20260101", "auto", "s3", "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()

    def sign(message):
        return hmac.new(key, message.encode(), hashlib.sha256).hexdigest()

    seed = sign(seed_message)
    empty_hash = hashlib.sha256(b"").hexdigest()
    first = sign(f"AWS4-HMAC-SHA256-PAYLOAD\n{timestamp}\n{scope}\n{seed}\n{empty_hash}\n"
                 f"{hashlib.sha256(b'abcd').hexdigest()}")
    terminal = sign(f"AWS4-HMAC-SHA256-PAYLOAD\n{timestamp}\n{scope}\n{first}\n{empty_hash}\n{empty_hash}")
    trailer = "x-amz-checksum-crc32:7YLNEQ==\n"
    trailer_digest = hashlib.sha256(trailer.encode()).hexdigest()
    trailer_signature = sign(f"AWS4-HMAC-SHA256-TRAILER\n{timestamp}\n{scope}\n{terminal}\n{trailer_digest}")
    if mutation == "chunk_signature":
        first = "0" * 64
    elif mutation == "terminal_signature":
        terminal = "0" * 64
    elif mutation == "trailer_signature":
        trailer_signature = "0" * 64
    body = (
        f"4;chunk-signature={first}\r\nabcd\r\n"
        f"0;chunk-signature={terminal}\r\n"
        f"x-amz-checksum-crc32:7YLNEQ==\r\nx-amz-trailer-signature:{trailer_signature}\r\n\r\n"
    ).encode()
    if mutation == "data":
        body = body.replace(b"abcd", b"abce")
    elif mutation == "trailer":
        body = body.replace(b"7YLNEQ==", b"AAAAAAAA")
    headers = {
        "Authorization": f"AWS4-HMAC-SHA256 Credential=test/{scope}, "
                         f"SignedHeaders=host;x-amz-date, Signature={seed}",
        "x-amz-date": timestamp, "x-amz-content-sha256": payload_hash,
        "content-encoding": "aws-chunked", "x-amz-decoded-content-length": "4",
        "x-amz-trailer": "x-amz-checksum-crc32",
    }

    def verify(**kwargs):
        stream = kwargs.pop("streaming")
        seed_valid = verifier["verify_signature_v4"](**kwargs, secret_key=secret)
        stream_valid = verifier["verify_streaming_signature"](
            kwargs["headers"], kwargs["query_params"], secret, kwargs["auth_info"], stream, True
        )
        return ({"allow": True, "user_id": 1, "streaming_verified": True} if seed_valid and stream_valid
                else {"allow": False, "reason": "invalid_signature"})

    monkeypatch.setattr(external, "verify_signature_sync", verify)
    monkeypatch.setattr(external, "check_s3_authorization", lambda **kwargs: True)
    monkeypatch.setenv("S3_ZONE_CONFIG", json.dumps({
        "test": {"bucket_name": "resource", "aws_s3_endpoint_url": endpoint}
    }))
    proxy = S3ProxyClient()
    monkeypatch.setattr(external, "s3_proxy", proxy)
    forwarded = []

    class EmptyStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b""

    async def send(request, **kwargs):
        forwarded.append(request)
        return httpx.Response(200, request=request, stream=EmptyStream())

    async def post_event(**kwargs):
        pass

    monkeypatch.setattr(proxy._client, "send", send)
    monkeypatch.setattr(external, "post_s3_event", post_event)
    app = FastAPI()
    app.include_router(external.router)
    app.state.mutation_event_limiter = None
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.put(path, headers=headers, content=body)
        assert response.status_code == status
        if status == 200:
            assert forwarded[0].content == b"abcd"
            if endpoint.endswith("storage.googleapis.com"):
                assert "content-md5" in forwarded[0].headers
            else:
                assert forwarded[0].headers["x-amz-checksum-crc32"] == "7YLNEQ=="
        else:
            assert not forwarded
    finally:
        await proxy.close()


@pytest.mark.asyncio
async def test_object_request_cannot_authorize_with_another_resource_prefix(monkeypatch):
    app = FastAPI()
    app.include_router(external.router)
    forwarded = []

    monkeypatch.setattr(external, "_verify_sigv4_request", lambda **kwargs: (1, None))
    monkeypatch.setattr(
        external, "check_s3_authorization",
        lambda **kwargs: kwargs["object_path"].startswith(f"{OWNED}/"),
    )

    async def proxy_request(**kwargs):
        forwarded.append(kwargs["path"])
        return Response(content=b"private data")

    monkeypatch.setattr(external.s3_proxy, "proxy_request", proxy_request)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(
            f"/resource/{PRIVATE}/data/contents/private.txt",
            params={"prefix": f"{OWNED}/data/contents/"},
            headers={"Authorization": AUTHORIZATION},
        )

    assert response.status_code == 403
    assert forwarded == []
