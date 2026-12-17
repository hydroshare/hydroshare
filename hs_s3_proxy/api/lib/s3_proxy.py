import base64
import binascii
import hashlib
import hmac
import json
import logging
import os
import re
import zlib
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlencode, quote, urlsplit
from xml.sax.saxutils import escape as xml_escape

import httpx
from awscrt.checksums import crc64nvme
from botocore.auth import S3SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials
from fastapi import Response
from fastapi.responses import StreamingResponse

logger = logging.getLogger("hs_s3_proxy")

# The client's own SigV4 params must not reach the backend: we re-sign with backend
# credentials, and an X-Amz-Signature in the query makes S3/GCS ignore our header.
_INBOUND_AUTH_PARAMS = frozenset({
    'x-amz-algorithm', 'x-amz-credential', 'x-amz-date', 'x-amz-expires',
    'x-amz-signedheaders', 'x-amz-signature', 'x-amz-security-token',
    'x-amz-content-sha256',
})
_AWS_CHUNKED_WRAPPER_HEADERS = frozenset({
    'x-amz-decoded-content-length',
    'x-amz-trailer',
})
_CHECKSUM_LENGTHS = {
    "x-amz-checksum-crc32": 4,
    "x-amz-checksum-crc32c": 4,
    "x-amz-checksum-crc64nvme": 8,
    "x-amz-checksum-sha1": 20,
    "x-amz-checksum-sha256": 32,
}

S3_PROXY_POOL_MAX_CONNECTIONS = int(os.environ.get("S3_PROXY_POOL_MAX_CONNECTIONS", "50"))
S3_PROXY_POOL_MAX_KEEPALIVE_CONNECTIONS = int(
    os.environ.get("S3_PROXY_POOL_MAX_KEEPALIVE_CONNECTIONS", "20")
)


def _latin1_safe(value: str) -> str:
    """Make a backend response header value survive starlette's latin-1 header encoding.

    GCS echoes response-content-disposition back verbatim, so a filename with non-latin-1
    characters (e.g. the U+202F in macOS screenshot names) would otherwise raise
    UnicodeEncodeError. Re-encoding puts the backend's original UTF-8 bytes on the wire.
    """
    try:
        value.encode('latin-1')
        return value
    except UnicodeEncodeError:
        return value.encode('utf-8').decode('latin-1')


def _s3_error_xml(code: str, message: str) -> bytes:
    return (
        f"<?xml version='1.0' encoding='UTF-8'?>"
        f"<Error><Code>{xml_escape(code)}</Code>"
        f"<Message>{xml_escape(message)}</Message></Error>"
    ).encode("utf-8")


def _header_value(headers: dict, name: str) -> Optional[str]:
    name = name.lower()
    for key, value in headers.items():
        if str(key).lower() == name:
            return str(value)
    return None


def _unwrap_aws_chunked(
    body: bytes, signed_chunks: Optional[list[dict[str, str]]] = None
) -> tuple[Optional[bytes], dict[str, str], Optional[str]]:
    """Decode AWS chunk framing and return the decoded body and trailers."""
    if not body:
        return None, {}, "Malformed aws-chunked body: missing terminal zero chunk"

    decoded = bytearray()
    position = 0

    while position < len(body):
        crlf = body.find(b"\r\n", position)
        lf = body.find(b"\n", position)
        if crlf >= 0 and (lf < 0 or crlf <= lf):
            line_end = crlf
            newline_length = 2
        elif lf >= 0:
            line_end = lf
            newline_length = 1
        else:
            return None, {}, "Malformed aws-chunked body: missing chunk-size line ending"

        chunk_line = body[position:line_end].strip()
        position = line_end + newline_length
        if not chunk_line:
            return None, {}, "Malformed aws-chunked body: empty chunk-size line"

        chunk_size_text = chunk_line.split(b";", 1)[0].strip()
        if signed_chunks is not None:
            match = re.fullmatch(rb"([0-9a-fA-F]+);chunk-signature=([0-9a-f]{64})", chunk_line)
            if not match:
                return None, {}, "Malformed aws-chunked body: invalid chunk signature"
        elif b"chunk-signature" in chunk_line.lower():
            return None, {}, "Unexpected signed chunk"
        try:
            chunk_size = int(chunk_size_text, 16)
        except ValueError:
            return None, {}, "Malformed aws-chunked body: invalid chunk size"

        if chunk_size == 0:
            if signed_chunks is not None:
                signed_chunks.append({"hash": hashlib.sha256(b"").hexdigest(),
                                      "signature": match.group(2).decode("ascii")})
            trailers = {}
            while position < len(body):
                line_end = body.find(b"\n", position)
                if line_end < 0:
                    return None, {}, "Malformed aws-chunked body: incomplete trailer"
                line = body[position:line_end].rstrip(b"\r")
                position = line_end + 1
                if not line:
                    if position != len(body):
                        return None, {}, "Malformed aws-chunked body: extra data after trailer"
                    return bytes(decoded), trailers, None
                try:
                    name, value = line.decode("ascii").split(":", 1)
                except (UnicodeDecodeError, ValueError):
                    return None, {}, "Malformed aws-chunked body: invalid trailer"
                name = name.strip().lower()
                if not name or name in trailers:
                    return None, {}, "Malformed aws-chunked body: duplicate or empty trailer"
                trailers[name] = value.strip()
            return None, {}, "Malformed aws-chunked body: incomplete trailer"

        if chunk_size < 0 or position + chunk_size > len(body):
            return None, {}, "Malformed aws-chunked body: truncated chunk"

        if signed_chunks is not None:
            signed_chunks.append({
                "hash": hashlib.sha256(body[position:position + chunk_size]).hexdigest(),
                "signature": match.group(2).decode("ascii"),
            })
        decoded.extend(body[position:position + chunk_size])
        position += chunk_size

        if body.startswith(b"\r\n", position):
            position += 2
        elif body.startswith(b"\n", position):
            position += 1
        else:
            return None, {}, "Malformed aws-chunked body: missing chunk data terminator"

    return None, {}, "Malformed aws-chunked body: missing terminal zero chunk"


def _is_aws_chunked(headers: dict) -> bool:
    content_encoding = _header_value(headers, "content-encoding") or ""
    encodings = {part.strip().lower() for part in content_encoding.split(",")}
    return (
        "aws-chunked" in encodings
        or any(_header_value(headers, name) is not None for name in _AWS_CHUNKED_WRAPPER_HEADERS)
    )


def _remove_headers(headers: dict, names: frozenset[str]) -> None:
    for key in list(headers):
        if str(key).lower() in names:
            del headers[key]


def _remove_aws_chunked_encoding(headers: dict) -> None:
    content_encoding = _header_value(headers, "content-encoding")
    if content_encoding is None:
        return

    remaining = [
        part.strip()
        for part in content_encoding.split(",")
        if part.strip().lower() != "aws-chunked"
    ]
    _remove_headers(headers, frozenset({"content-encoding"}))
    if remaining:
        headers["content-encoding"] = ", ".join(remaining)


def _normalize_outbound_payload(
    headers: dict,
    body: Optional[bytes],
    endpoint: str,
    signed_stream_verified: bool = False,
) -> tuple[bytes, dict, Optional[Response]]:
    outbound_body = body or b""
    outbound_headers = dict(headers)

    if not _is_aws_chunked(outbound_headers):
        return outbound_body, outbound_headers, None

    signed_chunks = [] if signed_stream_verified else None
    outbound_body, trailers, unwrap_error = _unwrap_aws_chunked(outbound_body, signed_chunks)
    if unwrap_error:
        logger.warning("Rejected malformed aws-chunked upload: %s", unwrap_error)
        return b"", outbound_headers, Response(
            content=_s3_error_xml("InvalidRequest", unwrap_error),
            status_code=400,
            media_type="application/xml",
        )
    if outbound_body is None:
        raise RuntimeError("Chunk decoder returned neither a body nor an error")

    declared_length = _header_value(outbound_headers, "x-amz-decoded-content-length")
    if declared_length is not None:
        try:
            expected_length = int(declared_length)
        except (TypeError, ValueError):
            return b"", outbound_headers, Response(
                content=_s3_error_xml(
                    "InvalidRequest",
                    "x-amz-decoded-content-length must be a non-negative integer",
                ),
                status_code=400,
                media_type="application/xml",
            )
        if expected_length < 0 or len(outbound_body) != expected_length:
            return b"", outbound_headers, Response(
                content=_s3_error_xml(
                    "InvalidRequest",
                    "Decoded content length does not match x-amz-decoded-content-length",
                ),
                status_code=400,
                media_type="application/xml",
            )

    if signed_stream_verified:
        trailers.pop("x-amz-trailer-signature", None)
    declared = _header_value(outbound_headers, "x-amz-trailer")
    declared_names = {name.strip().lower() for name in declared.split(",")} if declared is not None else set()
    if declared_names != set(trailers) or any(name not in _CHECKSUM_LENGTHS for name in trailers):
        return b"", outbound_headers, Response(
            content=_s3_error_xml("InvalidRequest", "Missing or unsupported checksum trailer"),
            status_code=400, media_type="application/xml",
        )

    host = (urlsplit(endpoint).hostname or "").lower()
    is_gcs = host == "storage.googleapis.com" or host.endswith(".storage.googleapis.com")
    for name, value in trailers.items():
        try:
            checksum = base64.b64decode(value, validate=True)
        except (binascii.Error, ValueError):
            checksum = b""
        if len(checksum) != _CHECKSUM_LENGTHS[name] or _header_value(outbound_headers, name) is not None:
            return b"", outbound_headers, Response(
                content=_s3_error_xml("InvalidRequest", "Invalid or duplicate checksum trailer"),
                status_code=400, media_type="application/xml",
            )
        if not is_gcs:
            outbound_headers[name] = value
            continue
        if name == "x-amz-checksum-crc32c":
            if _header_value(outbound_headers, "x-goog-hash") is not None:
                return b"", outbound_headers, Response(
                    content=_s3_error_xml("InvalidRequest", "Conflicting checksum headers"),
                    status_code=400, media_type="application/xml",
                )
            outbound_headers["x-goog-hash"] = f"crc32c={value}"
            continue

        if name == "x-amz-checksum-crc32":
            calculated = zlib.crc32(outbound_body).to_bytes(4, "big")
        elif name == "x-amz-checksum-crc64nvme":
            calculated = crc64nvme(outbound_body).to_bytes(8, "big")
        elif name == "x-amz-checksum-sha1":
            calculated = hashlib.sha1(outbound_body).digest()
        else:
            calculated = hashlib.sha256(outbound_body).digest()
        if not hmac.compare_digest(checksum, calculated):
            return b"", outbound_headers, Response(
                content=_s3_error_xml("BadDigest", "Checksum does not match the uploaded data"),
                status_code=400, media_type="application/xml",
            )
        if _header_value(outbound_headers, "content-md5") is None:
            outbound_headers["content-md5"] = base64.b64encode(
                hashlib.md5(outbound_body, usedforsecurity=False).digest()
            ).decode("ascii")

    _remove_headers(outbound_headers, _AWS_CHUNKED_WRAPPER_HEADERS)
    if is_gcs and trailers:
        _remove_headers(outbound_headers, frozenset({"x-amz-sdk-checksum-algorithm"}))
    _remove_aws_chunked_encoding(outbound_headers)
    return outbound_body, outbound_headers, None


@dataclass
class _ZoneBackend:
    """Per-bucket backend configuration resolved from S3_ZONE_CONFIG."""
    zone: str
    endpoint: str
    signer: Optional[S3SigV4Auth]
    bucket_name: str


def _build_signer(access_key: str, secret_key: str, region: str) -> Optional[S3SigV4Auth]:
    if access_key and secret_key:
        return S3SigV4Auth(Credentials(access_key, secret_key), "s3", region)
    return None


def _load_zone_config() -> dict[str, _ZoneBackend]:
    """Parse S3_ZONE_CONFIG (JSON) into a bucket-name → _ZoneBackend map.

        Expected JSON shape, matching ``RESOURCE_S3_ZONES_CONFIG``::

        {
          "hydroshare": {
            "bucket_name": "resource",    // required: the sole routable primary bucket name
            "alias":       "resource-2",  // optional: one additional routable name
                        "aws_s3_endpoint_url": "http://minio:9000",
                        "aws_access_key_id": "cuahsi",
                        "aws_secret_access_key": "devpassword"
          },
          "ciroh": { ... }
        }

        The JSON key is the logical zone name and is never itself registered as a routable
        bucket name. Buckets not present in the resulting map are rejected with NoSuchBucket.
    """
    raw = os.environ.get("S3_ZONE_CONFIG", "").strip()
    if not raw:
        return {}

    try:
        mapping: dict = json.loads(raw)
    except json.JSONDecodeError as exc:
        logger.error(f"Invalid S3_ZONE_CONFIG JSON: {exc}")
        return {}

    backends: dict[str, _ZoneBackend] = {}
    for key, cfg in mapping.items():
        if not isinstance(cfg, dict):
            logger.warning(f"S3_ZONE_CONFIG: ignoring non-dict entry for {key!r}")
            continue
        endpoint = cfg.get("aws_s3_endpoint_url")
        ak = cfg.get("aws_access_key_id", "")
        sk = cfg.get("aws_secret_access_key", "")
        region = cfg.get("region", "auto")
        zone_name = key
        if not endpoint:
            logger.warning(f"S3_ZONE_CONFIG: entry {key!r} has no endpoint, skipping")
            continue

        bucket_name = cfg.get("bucket_name")
        if not isinstance(bucket_name, str) or not bucket_name:
            logger.warning(f"S3_ZONE_CONFIG: entry {key!r} has no bucket_name, skipping")
            continue

        backend = _ZoneBackend(
            zone=zone_name,
            endpoint=endpoint,
            signer=_build_signer(ak, sk, region),
            bucket_name=bucket_name,
        )
        names_to_register = [bucket_name]
        alias = cfg.get("alias")
        if isinstance(alias, str) and alias:
            names_to_register.append(alias)
        seen = set()
        for name in names_to_register:
            if not name or name in seen:
                continue
            seen.add(name)
            backends[name] = backend
            logger.info(f"Zone config: bucket={name!r} → zone={zone_name!r} endpoint={endpoint}")

    return backends


class S3ProxyClient:
    """Proxies S3 requests to a backend S3-compatible storage service.

    All bucket → backend routing is driven exclusively by S3_ZONE_CONFIG.
    Requests for unconfigured buckets are rejected with 404 NoSuchBucket.
    """

    def __init__(self):
        self.timeout = float(os.environ.get("S3_PROXY_TIMEOUT", "300"))
        self._zone_backends: dict[str, _ZoneBackend] = _load_zone_config()
        self._client = httpx.AsyncClient(
            timeout=self.timeout,
            limits=httpx.Limits(
                max_connections=S3_PROXY_POOL_MAX_CONNECTIONS,
                max_keepalive_connections=S3_PROXY_POOL_MAX_KEEPALIVE_CONNECTIONS,
            ),
        )
        logger.info(f"S3 Proxy initialized: zone_buckets={sorted(self._zone_backends)}")

    # ------------------------------------------------------------------
    # Public helpers used by external.py for event routing
    # ------------------------------------------------------------------

    def zone_for_bucket(self, bucket: str) -> str:
        """Return the logical zone name for *bucket*, or the bucket name itself
        when no zone mapping is configured."""
        backend = self._backend_for_bucket(bucket)
        return backend.zone if backend else bucket

    # ------------------------------------------------------------------
    # Internal routing
    # ------------------------------------------------------------------

    def _backend_for_bucket(self, bucket: str) -> Optional[_ZoneBackend]:
        """Return the _ZoneBackend for *bucket*, or None if not configured."""
        return self._zone_backends.get(bucket)

    def is_configured_bucket(self, bucket: str) -> bool:
        """Return True when *bucket* exists in S3_ZONE_CONFIG or in one of its aliases."""
        return bucket in self._zone_backends

    def _build_backend_url(
        self,
        zone_backend: _ZoneBackend,
        path: str,
        query_params: dict,
    ) -> str:
        path_segments = path.split('/')
        for i, segment in enumerate(path_segments):
            if segment:
                path_segments[i] = zone_backend.bucket_name
                break

        encoded_path = '/'.join(quote(part, safe='') for part in path_segments)
        url = f"{zone_backend.endpoint}{encoded_path}"
        backend_params = {
            key: value
            for key, value in query_params.items()
            if key.lower() not in _INBOUND_AUTH_PARAMS
        }
        if backend_params:
            # quote, not quote_plus: botocore signs '+' literally but GCS
            # canonicalizes it as a space.
            url = f"{url}?{urlencode(backend_params, quote_via=quote)}"
        return url

    def _prepare_backend_request(
        self,
        method: str,
        url: str,
        zone_backend: _ZoneBackend,
        headers: dict,
        body: bytes,
    ) -> dict:
        outbound_headers = self._filter_headers(headers)
        if zone_backend.signer:
            aws_req = AWSRequest(
                method=method,
                url=url,
                data=body,
                headers=outbound_headers,
            )
            zone_backend.signer.add_auth(aws_req)
            outbound_headers = dict(aws_req.headers)

        # GCS frontends may append gzip(gfe), so this transport header
        # must not be signed.
        outbound_headers["accept-encoding"] = "identity"
        return outbound_headers

    async def close(self) -> None:
        await self._client.aclose()

    async def proxy_request(
        self,
        method: str,
        path: str,
        headers: dict,
        query_params: dict,
        body: Optional[bytes] = None,
        signed_stream_verified: bool = False,
    ) -> Response:
        """Proxy an S3 request to the backend storage, re-signing with backend credentials."""
        path_parts = [p for p in path.split('/') if p]
        if len(path_parts) < 1:
            return Response(
                content=_s3_error_xml("InvalidRequest", "Path must include a bucket"),
                status_code=400, media_type="application/xml",
            )

        # Resolve the bucket-specific backend; reject buckets not in zone config.
        bucket = path_parts[0]
        zone_backend = self._backend_for_bucket(bucket)
        if zone_backend is None:
            logger.warning(f"No zone config for bucket={bucket!r}")
            return Response(
                content=_s3_error_xml("NoSuchBucket", f"Bucket {bucket!r} is not served by this endpoint"),
                status_code=404, media_type="application/xml",
            )

        # The inbound path may use an alias; the backend only knows its own bucket_name.
        url = self._build_backend_url(zone_backend, path, query_params)
        outbound_body, outbound_headers, normalization_error = _normalize_outbound_payload(
            headers, body, zone_backend.endpoint, signed_stream_verified
        )
        if normalization_error:
            return normalization_error
        outbound_headers = self._prepare_backend_request(
            method, url, zone_backend, outbound_headers, outbound_body
        )

        logger.info(f"Proxying {method} request to {url}")

        try:
            request = self._client.build_request(
                method=method, url=url, headers=outbound_headers,
                content=outbound_body if outbound_body else None,
            )
            response = await self._client.send(request, follow_redirects=False, stream=True)
            response_headers = self._filter_response_headers(dict(response.headers))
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

            async def stream_response():
                try:
                    async for chunk in response.aiter_raw():
                        yield chunk
                finally:
                    await response.aclose()

            return StreamingResponse(
                stream_response(), status_code=response.status_code, headers=response_headers
            )

        except httpx.TimeoutException:
            logger.error("Timeout proxying request")
            return Response(
                content=_s3_error_xml("SlowDown", "Backend storage timed out"),
                status_code=504, media_type="application/xml",
            )
        except httpx.RequestError as e:
            logger.error(f"Error proxying request: {e}")
            return Response(
                content=_s3_error_xml("InternalError", "Backend storage unreachable"),
                status_code=502, media_type="application/xml",
            )

    def _filter_headers(self, headers: dict) -> dict:
        """Whitelist only the S3-meaningful request headers we want to forward.

        Anything we forward gets folded into the SigV4 canonical request by the signer.
        If a header is present at sign time but gets mutated in flight (by Cloud Run
        egress, the GCP frontend, or any hop in between), GCS will see a different
        canonical request and the signature will not match. We sidestep that by only
        forwarding headers S3 actually acts on, and letting httpx/the signer handle
        transport/auth headers itself.
        """
        allow = {
            # Request payload metadata
            'content-type', 'content-md5', 'content-encoding', 'x-goog-hash',
            'content-language', 'content-disposition',
            # Caching / conditional requests
            'cache-control', 'expires',
            'if-modified-since', 'if-unmodified-since',
            'if-match', 'if-none-match',
            'range',
        }
        return {
            k: v for k, v in headers.items()
            if k.lower() in allow
            or (k.lower().startswith('x-amz-')
                and k.lower() not in {'x-amz-date', 'x-amz-content-sha256', 'x-amz-security-token', })
        }

    def _filter_response_headers(self, headers: dict) -> dict:
        """Filter out hop-by-hop headers from the backend response."""
        exclude = {
            'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization',
            'te', 'trailer', 'transfer-encoding', 'upgrade',
            'content-encoding', 'content-length'
        }
        return {k: _latin1_safe(v) for k, v in headers.items() if k.lower() not in exclude}
