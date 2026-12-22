import logging
import os
import hashlib
import xml.etree.ElementTree as ET
import re
from fastapi import APIRouter, Request, Response
from api.lib.auth_service import verify_signature_sync
from api.lib.authorization import check_s3_authorization
from api.lib.event_service import notify_s3_operation
from api.lib.s3_auth import (
    RESOURCE_ID_RE,
    get_query_param_case_insensitive,
    get_s3_action_from_request,
    parse_authorization_header,
    parse_presigned_auth_query,
    parse_s3_path,
)
from api.lib.s3_proxy import (
    S3ProxyClient, VerifiedChunkedPayload, _is_aws_chunked, _s3_error_xml, _unwrap_aws_chunked,
)
from api.lib.s3_transport import BackendStreamingResponse

logger = logging.getLogger("hs_s3_proxy")
DEBUG_HEADERS = os.environ.get("S3_PROXY_DEBUG_HEADERS", "false").lower() == "true"

SIGNED_STREAMS = {
    "STREAMING-AWS4-HMAC-SHA256-PAYLOAD",
    "STREAMING-AWS4-HMAC-SHA256-PAYLOAD-TRAILER",
}


def _invalid_stream(message):
    return Response(content=_s3_error_xml("InvalidRequest", message), status_code=400, media_type="application/xml")


def _parse_delete_object_keys(body: bytes) -> list[str]:
    if not body:
        return []
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        logger.warning("Failed to parse DeleteObjects request body")
        return []
    keys = []
    for obj in root.findall("{*}Object"):
        key = obj.findtext("{*}Key")
        if key:
            keys.append(key)
    return keys


router = APIRouter()
s3_proxy = S3ProxyClient()


def _verify_sigv4_request(method, path, headers, query_params, body, auth_info, is_presigned):
    """Return the user and verified stream, or an authentication error."""
    payload_hash = headers.get('x-amz-content-sha256') or headers.get('X-Amz-Content-Sha256')
    if not payload_hash and is_presigned:
        payload_hash = get_query_param_case_insensitive(query_params, 'X-Amz-Content-Sha256')
    # Presigned GET/HEAD requests commonly use unsigned payload semantics.
    if not payload_hash and is_presigned:
        payload_hash = 'UNSIGNED-PAYLOAD'
    if not payload_hash:
        payload_hash = hashlib.sha256(body if body else b'').hexdigest()

    streaming = None
    decoded_body = None
    trailers = {}
    if payload_hash in SIGNED_STREAMS:
        chunks = []
        if not _is_aws_chunked(headers):
            return None, None, _invalid_stream("Missing aws-chunked encoding")
        decoded_body, trailers, error = _unwrap_aws_chunked(body, chunks)
        if error:
            return None, None, _invalid_stream(error)
        if decoded_body is None:
            raise RuntimeError("Chunk decoder returned neither a body nor an error")
        trailer_signature = trailers.pop("x-amz-trailer-signature", None)
        has_trailer = payload_hash.endswith("-TRAILER")
        if has_trailer:
            invalid_signed_trailer = (
                not trailers
                or not trailer_signature
                or re.fullmatch(r"[0-9a-f]{64}", trailer_signature) is None
            )
        else:
            invalid_signed_trailer = bool(trailers or trailer_signature)
        if invalid_signed_trailer:
            return None, None, _invalid_stream("Invalid signed trailer")
        streaming = {"chunks": chunks, "trailers": trailers, "trailer_signature": trailer_signature}
    elif payload_hash.startswith("STREAMING-") and payload_hash != "STREAMING-UNSIGNED-PAYLOAD-TRAILER":
        return None, None, _invalid_stream("Unsupported streaming signature")

    verification_args = {}
    if streaming is not None:
        verification_args["streaming"] = streaming
    result = verify_signature_sync(
        method=method, path=path, headers=headers,
        query_params=query_params, payload_hash=payload_hash,
        auth_info=auth_info,
        **verification_args,
    )
    if result.get("allow") and streaming is not None and result.get("streaming_verified") is not True:
        logger.warning(
            "Streaming request allowed, but streaming verification was not confirmed: "
            "method=%s path=%s streaming_verified=%r",
            method,
            path,
            result.get("streaming_verified"),
        )
    if result.get("allow") and (streaming is None or result.get("streaming_verified") is True):
        verified_stream = VerifiedChunkedPayload(decoded_body, trailers) if decoded_body is not None else None
        return result.get("user_id"), verified_stream, None

    error = result.get("reason")
    if error == "invalid_signature":
        return None, None, Response(
            content=b"<Error><Code>SignatureDoesNotMatch</Code><Message>The request signature we "
                    b"calculated does not match the signature you provided.</Message></Error>",
            status_code=403, media_type="application/xml",
        )
    if error == "auth_service_error":
        return None, None, Response(
            content=b"<Error><Code>InternalError</Code><Message>Internal Server Error</Message></Error>",
            status_code=500, media_type="application/xml",
        )
    return None, None, Response(
        content=b"<Error><Code>AccessDenied</Code><Message>Access Denied</Message></Error>",
        status_code=403, media_type="application/xml",
    )


@router.get("/health")
async def health_check():
    return {"status": "healthy"}


@router.api_route("/{full_path:path}", methods=["GET", "PUT", "POST", "DELETE", "HEAD"])
async def proxy_s3_request(request: Request, full_path: str):
    method = request.method
    headers = dict(request.headers)
    query_params = dict(request.query_params)
    body = await request.body()

    if DEBUG_HEADERS:
        cookie_names = sorted(request.cookies.keys())
        cookie_lengths = {name: len(value or "") for name, value in request.cookies.items()}
        logger.info(
            "Proxy request debug: method=%s path=/%s cookie_names=%s cookie_lengths=%s",
            method,
            full_path,
            cookie_names,
            cookie_lengths,
        )

    path = f"/{full_path}"
    bucket, object_path = parse_s3_path(path)
    # The prefix query parameter is only meaningful for bucket-level listings. When the URL names an
    # object key, authorize against that key, since it is what is actually forwarded to S3.
    if not object_path:
        object_path = query_params.get("prefix", object_path)
    logger.info(f"Received {method} request for bucket={bucket}, object={object_path}")

    auth_header = headers.get('authorization', '')
    auth_info = parse_authorization_header(auth_header)
    is_presigned = False
    if not auth_info:
        auth_info = parse_presigned_auth_query(query_params)
        is_presigned = auth_info is not None

    if auth_info:
        username = auth_info['access_key'].split(":")[0]
        user_id, verified_stream, error_response = _verify_sigv4_request(
            method=method,
            path=path,
            headers=headers,
            query_params=query_params,
            body=body,
            auth_info=auth_info,
            is_presigned=is_presigned,
        )
        if error_response:
            return error_response
    else:
        return Response(content=b"<Error><Code>AccessDenied</Code><Message>Access Denied</Message></Error>",
                        status_code=403, media_type="application/xml")

    action = get_s3_action_from_request(method, path, query_params)
    logger.info(f"S3 Action: {action} for user: {username}")

    authz_bucket = bucket or ""
    authz_prefix = object_path or ""
    if s3_proxy.is_configured_bucket(bucket):
        path_parts = (object_path or "").split("/", 2)
        if len(path_parts) >= 2 and RESOURCE_ID_RE.fullmatch(path_parts[1]):
            authz_bucket = path_parts[0]
            authz_prefix = "/".join(path_parts[1:])

    authz_prefixes = None
    if action == "s3:DeleteObjects":
        authz_prefixes = _parse_delete_object_keys(body)
        if len(authz_prefixes) == 1:
            authz_prefix = authz_prefixes[0]

    try:
        authorized = check_s3_authorization(
            username=username, action=action,
            bucket=authz_bucket, object_path=authz_prefix, prefixes=authz_prefixes,
        )
    except Exception as e:
        logger.error(f"Error checking authorization: {e}", exc_info=True)
        return Response(content=b"<Error><Code>InternalError</Code><Message>Internal Server Error</Message></Error>",
                        status_code=500, media_type="application/xml")

    if not authorized:
        logger.warning(f"Access denied for user {username} to {action} on {authz_bucket}/{authz_prefix}")
        return Response(content=b"<Error><Code>AccessDenied</Code><Message>Access Denied</Message></Error>",
                        status_code=403, media_type="application/xml")

    logger.info(f"Access granted for user {username} to {action} on {authz_bucket}/{authz_prefix}")

    try:
        response = await s3_proxy.proxy_request(
            method=method, path=path, headers=headers,
            query_params=query_params, body=body if body else None,
            verified_stream=verified_stream,
        )
    except Exception as e:
        logger.error(f"Error proxying request: {e}", exc_info=True)
        return Response(content=b"<Error><Code>InternalError</Code><Message>Internal Server Error</Message></Error>",
                        status_code=500, media_type="application/xml")

    try:
        await notify_s3_operation(
            action=action, status_code=response.status_code, bucket=authz_bucket,
            object_path=authz_prefix, prefixes=authz_prefixes, username=username,
            user_id=user_id, zone=s3_proxy.zone_for_bucket(authz_bucket),
            request=request,
        )
    except BaseException:
        if isinstance(response, BackendStreamingResponse):
            await response.aclose()
        raise
    return response
