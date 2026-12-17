import gzip
import json

import httpx
import pytest

from hs_s3_proxy.api.lib.s3_proxy import S3ProxyClient


def test_bucket_aliases_are_accepted(monkeypatch):
    monkeypatch.setenv(
        "S3_ZONE_CONFIG",
        json.dumps(
            {
                "hydroshare": {
                    "bucket_name": "resource",
                    "aws_s3_endpoint_url": "http://minio:9000",
                    "aws_access_key_id": "cuahsi",
                    "aws_secret_access_key": "devpassword",
                    "alias": "hydroshare-resource",
                }
            }
        ),
    )

    proxy = S3ProxyClient()

    assert proxy.is_configured_bucket("resource")
    assert proxy.is_configured_bucket("hydroshare-resource")
    assert not proxy.is_configured_bucket("hydroshare")
    assert proxy.zone_for_bucket("hydroshare-resource") == "hydroshare"
    assert proxy._backend_for_bucket("resource") is proxy._backend_for_bucket("hydroshare-resource")


@pytest.mark.asyncio
async def test_proxy_request_rewrites_alias_to_bucket_name(monkeypatch):
    monkeypatch.setenv(
        "S3_ZONE_CONFIG",
        json.dumps(
            {
                "hydroshare": {
                    "bucket_name": "resource",
                    "aws_s3_endpoint_url": "http://minio:9000",
                    "aws_access_key_id": "cuahsi",
                    "aws_secret_access_key": "devpassword",
                    "alias": "hydroshare-resource",
                }
            }
        ),
    )

    proxy = S3ProxyClient()

    captured = {}

    async def fake_send(request, follow_redirects=None, stream=False):
        captured["url"] = str(request.url)
        captured["headers"] = request.headers
        return httpx.Response(200, request=request)

    monkeypatch.setattr(proxy._client, "send", fake_send)

    await proxy.proxy_request(
        method="GET", path="/hydroshare-resource/some/object.txt",
        headers={}, query_params={},
    )

    assert captured["url"] == "http://minio:9000/resource/some/object.txt"


@pytest.mark.asyncio
async def test_proxy_does_not_sign_accept_encoding(monkeypatch):
    monkeypatch.setenv(
        "S3_ZONE_CONFIG",
        json.dumps({
            "hydroshare": {
                "bucket_name": "resource",
                "aws_s3_endpoint_url": "https://storage.googleapis.com",
                "aws_access_key_id": "test-key",
                "aws_secret_access_key": "test-secret",
            }
        }),
    )
    proxy = S3ProxyClient()
    captured = {}

    async def fake_send(request, follow_redirects=None, stream=False):
        captured["headers"] = request.headers
        return httpx.Response(200, request=request)

    monkeypatch.setattr(proxy._client, "send", fake_send)
    await proxy.proxy_request(
        method="GET",
        path="/resource",
        headers={},
        query_params={"list-type": "2", "prefix": "data/contents/"},
    )

    assert captured["headers"]["accept-encoding"] == "identity"
    authorization = captured["headers"]["authorization"]
    signed_headers = authorization.split("SignedHeaders=", 1)[1].split(",", 1)[0].split(";")
    assert "host" in signed_headers
    assert "accept-encoding" not in signed_headers


@pytest.mark.asyncio
async def test_proxy_unwraps_aws_chunked_upload(monkeypatch):
    monkeypatch.setenv(
        "S3_ZONE_CONFIG",
        json.dumps({
            "hydroshare": {
                "bucket_name": "resource",
                "aws_s3_endpoint_url": "http://minio:9000",
                "aws_access_key_id": "test-key",
                "aws_secret_access_key": "test-secret",
            }
        }),
    )
    proxy = S3ProxyClient()
    payload = b"rc-4.1.1 upload test"
    wrapped = (
        b"14\r\n"
        + payload
        + b"\r\n"
        + b"0\r\n"
        + b"x-amz-checksum-crc32:7CpbXQ==\r\n"
        + b"\r\n"
    )
    captured = {}

    async def fake_send(request, **kwargs):
        captured["body"] = request.content
        captured["headers"] = dict(request.headers)
        return httpx.Response(200, request=request)

    monkeypatch.setattr(proxy._client, "send", fake_send)

    try:
        response = await proxy.proxy_request(
            method="PUT",
            path="/resource/object.txt",
            headers={
                "content-encoding": "aws-chunked",
                "x-amz-decoded-content-length": str(len(payload)),
                "x-amz-trailer": "x-amz-checksum-crc32",
                "content-length": str(len(wrapped)),
                "content-type": "text/plain",
            },
            query_params={},
            body=wrapped,
        )
        assert response.status_code == 200
        assert captured["body"] == payload
        assert captured["headers"]["x-amz-checksum-crc32"] == "7CpbXQ=="
        assert "x-amz-checksum-crc32" in captured["headers"]["authorization"]
        assert "x-amz-decoded-content-length" not in captured["headers"]
        assert "x-amz-trailer" not in captured["headers"]
        assert "aws-chunked" not in captured["headers"].get("content-encoding", "")
    finally:
        await proxy.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "algorithm,value,expected_header,expected_value",
    [
        ("crc32", "y/Q5Jg==", "content-md5", "JfnnlDI7RTiF9RgfG2JNCw=="),
        ("crc32c", "4waSgw==", "x-goog-hash", "crc32c=4waSgw=="),
        ("crc64nvme", "rosUhgp5mIg=", "content-md5", "JfnnlDI7RTiF9RgfG2JNCw=="),
        ("sha1", "98O8HYCOBHMq32eZZczDTKeuNEE=", "content-md5", "JfnnlDI7RTiF9RgfG2JNCw=="),
        ("sha256", "FeKw08M4keuw8e9gnsQZQgwg4yDOlMZfvIwzEkSOsiU=",
         "content-md5", "JfnnlDI7RTiF9RgfG2JNCw=="),
    ],
)
@pytest.mark.parametrize("query_params", [{}, {"partNumber": "1", "uploadId": "test"}])
async def test_proxy_forwards_checksum_to_gcs(
    monkeypatch, algorithm, value, expected_header, expected_value, query_params
):
    monkeypatch.setenv(
        "S3_ZONE_CONFIG",
        json.dumps({"hydroshare": {
            "bucket_name": "resource",
            "aws_s3_endpoint_url": "https://storage.googleapis.com",
            "aws_access_key_id": "test-key",
            "aws_secret_access_key": "test-secret",
        }}),
    )
    proxy = S3ProxyClient()
    captured = {}

    async def fake_send(request, **kwargs):
        captured["request"] = request
        return httpx.Response(200, request=request)

    monkeypatch.setattr(proxy._client, "send", fake_send)
    name = f"x-amz-checksum-{algorithm}"
    try:
        response = await proxy.proxy_request(
            method="PUT",
            path="/resource/object.bin",
            headers={
                "content-encoding": "aws-chunked",
                "x-amz-decoded-content-length": "9",
                "x-amz-trailer": name,
                "x-amz-sdk-checksum-algorithm": algorithm.upper(),
            },
            query_params=query_params,
            body=f"9\r\n123456789\r\n0\r\n{name}:{value}\r\n\r\n".encode(),
        )
        request = captured["request"]
        assert response.status_code == 200
        assert request.content == b"123456789"
        assert request.headers[expected_header] == expected_value
        assert expected_header in request.headers["authorization"]
        assert name not in request.headers
        assert "x-amz-sdk-checksum-algorithm" not in request.headers
    finally:
        await proxy.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("trailer", [
    b"",
    b"x-amz-checksum-crc32:not-base64\r\n",
    b"x-amz-checksum-crc32:AAAAAA==\r\nx-amz-checksum-crc32:AAAAAA==\r\n",
    b"x-amz-checksum-unknown:AAAAAA==\r\n",
])
async def test_proxy_rejects_invalid_checksum_trailers(monkeypatch, trailer):
    monkeypatch.setenv(
        "S3_ZONE_CONFIG",
        json.dumps({"hydroshare": {
            "bucket_name": "resource",
            "aws_s3_endpoint_url": "http://minio:9000",
        }}),
    )
    proxy = S3ProxyClient()
    sent = []

    async def fake_send(request, **kwargs):
        sent.append(request)
        return httpx.Response(200, request=request)

    monkeypatch.setattr(proxy._client, "send", fake_send)
    try:
        response = await proxy.proxy_request(
            method="PUT",
            path="/resource/object.bin",
            headers={"content-encoding": "aws-chunked", "x-amz-trailer": "x-amz-checksum-crc32"},
            query_params={},
            body=b"1\r\na\r\n0\r\n" + trailer + b"\r\n",
        )
        assert response.status_code == 400
        assert not sent
    finally:
        await proxy.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("algorithm,value", [
    ("crc32", "AAAAAA=="),
    ("crc64nvme", "AAAAAAAAAAA="),
    ("sha1", "AAAAAAAAAAAAAAAAAAAAAAAAAAA="),
    ("sha256", "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="),
])
async def test_proxy_rejects_bad_checksum_trailer_for_gcs(monkeypatch, algorithm, value):
    monkeypatch.setenv(
        "S3_ZONE_CONFIG",
        json.dumps({"hydroshare": {
            "bucket_name": "resource",
            "aws_s3_endpoint_url": "https://storage.googleapis.com",
        }}),
    )
    proxy = S3ProxyClient()
    sent = []

    async def fake_send(request, **kwargs):
        sent.append(request)
        return httpx.Response(200, request=request)

    monkeypatch.setattr(proxy._client, "send", fake_send)
    name = f"x-amz-checksum-{algorithm}"
    try:
        response = await proxy.proxy_request(
            method="PUT",
            path="/resource/object.txt",
            headers={
                "content-encoding": "aws-chunked",
                "x-amz-decoded-content-length": "4",
                "x-amz-trailer": name,
            },
            query_params={},
            body=f"4\r\nabcd\r\n0\r\n{name}:{value}\r\n\r\n".encode(),
        )
        assert response.status_code == 400
        assert sent == []
    finally:
        await proxy.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "endpoint,algorithm,value,expected_header",
    [
        ("http://minio:9000", "crc32", "AAAAAA==", "x-amz-checksum-crc32"),
        ("https://storage.googleapis.com", "crc32c", "AAAAAA==", "x-goog-hash"),
    ],
)
async def test_proxy_propagates_backend_checksum_failure(
    monkeypatch, endpoint, algorithm, value, expected_header
):
    monkeypatch.setenv(
        "S3_ZONE_CONFIG",
        json.dumps({"hydroshare": {"bucket_name": "resource", "aws_s3_endpoint_url": endpoint}}),
    )
    proxy = S3ProxyClient()
    sent = []

    async def fake_send(request, **kwargs):
        sent.append(request)
        return httpx.Response(
            400, request=request, stream=httpx.ByteStream(b"<Error><Code>BadDigest</Code></Error>")
        )

    monkeypatch.setattr(proxy._client, "send", fake_send)
    name = f"x-amz-checksum-{algorithm}"
    try:
        response = await proxy.proxy_request(
            method="PUT",
            path="/resource/object.bin",
            headers={"content-encoding": "aws-chunked", "x-amz-trailer": name},
            query_params={"partNumber": "1", "uploadId": "test"},
            body=f"4\r\nabcd\r\n0\r\n{name}:{value}\r\n\r\n".encode(),
        )
        assert response.status_code == 400
        assert expected_header in sent[0].headers
        assert b"BadDigest" in b"".join([chunk async for chunk in response.body_iterator])
    finally:
        await proxy.close()


@pytest.mark.asyncio
async def test_proxy_unwraps_multiple_aws_chunks(monkeypatch):
    monkeypatch.setenv(
        "S3_ZONE_CONFIG",
        json.dumps({
            "hydroshare": {
                "bucket_name": "resource",
                "aws_s3_endpoint_url": "http://minio:9000",
            }
        }),
    )
    proxy = S3ProxyClient()
    payload = b"first-second"
    wrapped = b"5\r\nfirst\r\n7\r\n-second\r\n0\r\n\r\n"
    captured = {}

    async def fake_send(request, **kwargs):
        captured["body"] = request.content
        return httpx.Response(200, request=request)

    monkeypatch.setattr(proxy._client, "send", fake_send)

    try:
        response = await proxy.proxy_request(
            method="PUT",
            path="/resource/object.bin",
            headers={
                "content-encoding": "aws-chunked",
                "x-amz-decoded-content-length": str(len(payload)),
            },
            query_params={},
            body=wrapped,
        )
        assert response.status_code == 200
        assert captured["body"] == payload
    finally:
        await proxy.close()


@pytest.mark.asyncio
async def test_proxy_rejects_aws_chunked_decoded_length_mismatch(monkeypatch):
    monkeypatch.setenv(
        "S3_ZONE_CONFIG",
        json.dumps({
            "hydroshare": {
                "bucket_name": "resource",
                "aws_s3_endpoint_url": "http://minio:9000",
            }
        }),
    )
    proxy = S3ProxyClient()
    wrapped = b"4\r\nabcd\r\n0\r\n\r\n"

    try:
        response = await proxy.proxy_request(
            method="PUT",
            path="/resource/object.txt",
            headers={
                "content-encoding": "aws-chunked",
                "x-amz-decoded-content-length": "5",
                "x-amz-trailer": "x-amz-checksum-crc32",
            },
            query_params={},
            body=wrapped,
        )
        assert response.status_code == 400
        assert b"Decoded content length" in response.body
    finally:
        await proxy.close()


@pytest.mark.asyncio
async def test_proxy_preserves_other_content_encodings(monkeypatch):
    monkeypatch.setenv(
        "S3_ZONE_CONFIG",
        json.dumps({
            "hydroshare": {
                "bucket_name": "resource",
                "aws_s3_endpoint_url": "http://minio:9000",
            }
        }),
    )
    proxy = S3ProxyClient()
    captured = {}

    async def fake_send(request, **kwargs):
        captured["body"] = request.content
        captured["headers"] = dict(request.headers)
        return httpx.Response(200, request=request)

    monkeypatch.setattr(proxy._client, "send", fake_send)

    try:
        response = await proxy.proxy_request(
            method="PUT",
            path="/resource/object.bin",
            headers={
                "content-encoding": "gzip, aws-chunked",
                "x-amz-decoded-content-length": "7",
            },
            query_params={},
            body=b"7\r\npayload\r\n0\r\n\r\n",
        )
        assert response.status_code == 200
        assert captured["body"] == b"payload"
        assert captured["headers"]["content-encoding"] == "gzip"
    finally:
        await proxy.close()


@pytest.mark.asyncio
async def test_proxy_rejects_empty_aws_chunked_body(monkeypatch):
    monkeypatch.setenv(
        "S3_ZONE_CONFIG",
        json.dumps({
            "hydroshare": {
                "bucket_name": "resource",
                "aws_s3_endpoint_url": "http://minio:9000",
            }
        }),
    )
    proxy = S3ProxyClient()

    try:
        response = await proxy.proxy_request(
            method="PUT",
            path="/resource/empty.bin",
            headers={"content-encoding": "aws-chunked"},
            query_params={},
            body=b"",
        )
        assert response.status_code == 400
    finally:
        await proxy.close()


@pytest.mark.asyncio
async def test_proxy_rejects_malformed_aws_chunked_body(monkeypatch):
    monkeypatch.setenv(
        "S3_ZONE_CONFIG",
        json.dumps({
            "hydroshare": {
                "bucket_name": "resource",
                "aws_s3_endpoint_url": "http://minio:9000",
            }
        }),
    )
    proxy = S3ProxyClient()

    try:
        response = await proxy.proxy_request(
            method="PUT",
            path="/resource/object.txt",
            headers={
                "content-encoding": "aws-chunked",
                "x-amz-decoded-content-length": "4",
            },
            query_params={},
            body=b"not-a-size\r\ndata\r\n",
        )
        assert response.status_code == 400
        assert b"invalid chunk size" in response.body
    finally:
        await proxy.close()


@pytest.mark.asyncio
async def test_range_response_streams_raw_bytes(monkeypatch):
    monkeypatch.setenv(
        "S3_ZONE_CONFIG",
        json.dumps({
            "hydroshare": {
                "bucket_name": "resource",
                "aws_s3_endpoint_url": "http://minio:9000",
            }
        }),
    )
    proxy = S3ProxyClient()
    body = gzip.compress(b"range bytes")
    request_headers = {}

    async def fake_send(request, follow_redirects=None, stream=False):
        request_headers.update(request.headers)
        return httpx.Response(
            206,
            headers={
                "Content-Range": f"bytes 0-{len(body) - 1}/{len(body) * 2}",
                "Content-Length": str(len(body)),
                "Content-Encoding": "gzip",
            },
            stream=httpx.ByteStream(body),
            request=request,
        )

    monkeypatch.setattr(proxy._client, "send", fake_send)
    response = await proxy.proxy_request(
        method="GET",
        path="/resource/object.bin",
        headers={"range": f"bytes=0-{len(body) - 1}"},
        query_params={},
    )

    streamed_body = b"".join([chunk async for chunk in response.body_iterator])
    assert response.status_code == 206
    assert response.headers["content-range"] == f"bytes 0-{len(body) - 1}/{len(body) * 2}"
    assert "content-length" not in response.headers
    assert request_headers["accept-encoding"] == "identity"
    assert streamed_body == body


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [200, 206])
async def test_partial_response_omits_whole_object_checksum(monkeypatch, status_code):
    monkeypatch.setenv(
        "S3_ZONE_CONFIG",
        json.dumps({
            "hydroshare": {
                "bucket_name": "resource",
                "aws_s3_endpoint_url": "http://minio:9000",
            }
        }),
    )
    proxy = S3ProxyClient()

    async def fake_send(request, **kwargs):
        headers = {
            "x-amz-checksum-crc32c": "gr3tBA==",
            "x-amz-checksum-type": "FULL_OBJECT",
            "etag": '"object-etag"',
        }
        if status_code == 206:
            headers["content-range"] = "bytes 0-3/100"
        return httpx.Response(
            status_code, headers=headers, stream=httpx.ByteStream(b"data"), request=request
        )

    monkeypatch.setattr(proxy._client, "send", fake_send)
    try:
        response = await proxy.proxy_request(
            method="GET", path="/resource/object.bin", headers={}, query_params={}
        )
        assert b"".join([chunk async for chunk in response.body_iterator]) == b"data"
        assert response.headers["etag"] == '"object-etag"'
        assert ("x-amz-checksum-crc32c" in response.headers) == (status_code == 200)
        assert ("x-amz-checksum-type" in response.headers) == (status_code == 200)
        if status_code == 206:
            assert response.headers["content-range"] == "bytes 0-3/100"
    finally:
        await proxy.close()
