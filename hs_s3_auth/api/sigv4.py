import hashlib
import hmac
import logging
import re
from urllib.parse import quote

logger = logging.getLogger("micro-auth")


def _signing_key(secret_key: str, date: str, region: str, service: str) -> bytes:
    key = ('AWS4' + secret_key).encode('utf-8')
    for part in (date, region, service, 'aws4_request'):
        key = hmac.new(key, part.encode('utf-8'), hashlib.sha256).digest()
    return key


def verify_streaming_signature(
    headers: dict, query_params: dict, secret_key: str, auth_info: dict, streaming: dict, has_trailer: bool
) -> bool:
    """Verify a chunk signature chain and, when present, its signed trailers."""
    chunks = streaming.get("chunks")
    trailers = streaming.get("trailers")
    trailer_signature = streaming.get("trailer_signature")
    if not isinstance(chunks, list) or not chunks or not isinstance(trailers, dict):
        return False
    empty_hash = hashlib.sha256(b"").hexdigest()
    if not isinstance(chunks[-1], dict) or chunks[-1].get("hash") != empty_hash:
        return False
    if has_trailer != bool(trailers) or has_trailer != bool(trailer_signature):
        return False

    date = auth_info["date"]
    scope = f"{date}/{auth_info['region']}/{auth_info['service']}/aws4_request"
    amz_date = next((str(v) for k, v in headers.items() if k.lower() == "x-amz-date"), None)
    if not amz_date:
        amz_date = next((str(v) for k, v in query_params.items() if k.lower() == "x-amz-date"), None)
    if not amz_date:
        return False
    key = _signing_key(secret_key, date, auth_info["region"], auth_info["service"])
    previous = auth_info["signature"]

    for chunk in chunks:
        if not isinstance(chunk, dict):
            return False
        digest, signature = chunk.get("hash"), chunk.get("signature")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            return False
        if not isinstance(signature, str) or not re.fullmatch(r"[0-9a-f]{64}", signature):
            return False
        string_to_sign = "\n".join(
            ["AWS4-HMAC-SHA256-PAYLOAD", amz_date, scope, previous, empty_hash, digest]
        )
        expected = hmac.new(key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signature):
            return False
        previous = signature

    if has_trailer:
        if not isinstance(trailer_signature, str) or not re.fullmatch(r"[0-9a-f]{64}", trailer_signature):
            return False
        if any(not isinstance(k, str) or not isinstance(v, str) for k, v in trailers.items()):
            return False
        canonical = "".join(f"{name}:{' '.join(value.split())}\n" for name, value in sorted(trailers.items()))
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        string_to_sign = "\n".join(["AWS4-HMAC-SHA256-TRAILER", amz_date, scope, previous, digest])
        expected = hmac.new(key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, trailer_signature)
    return True


def verify_signature_v4(
    method: str,
    path: str,
    headers: dict,
    query_params: dict,
    payload_hash: str,
    secret_key: str,
    auth_info: dict,
) -> bool:
    """Verify AWS Signature Version 4 given a precomputed payload hash."""
    try:
        provided_signature = auth_info['signature']
        signed_headers_str = auth_info['signed_headers']
        date = auth_info['date']
        region = auth_info['region']
        service = auth_info['service']

        canonical_uri = quote(path, safe='/~')

        # X-Amz-Signature is excluded from the canonical query string of a presigned
        # request — the signer could not have included its own signature.
        canonical_query_string = '&'.join(
            f"{quote(k, safe='~')}={quote(str(v), safe='~')}"
            for k, v in sorted(query_params.items())
            if k.lower() != 'x-amz-signature'
        )

        signed_header_names = [h.strip() for h in signed_headers_str.split(';')]
        canonical_headers = []
        for header_name in signed_header_names:
            header_value = None
            for k, v in headers.items():
                if k.lower() == header_name:
                    header_value = v
                    break
            if header_value:
                header_value = ' '.join(header_value.split())
                canonical_headers.append(f"{header_name}:{header_value}")

        canonical_headers_str = '\n'.join(canonical_headers) + '\n'

        canonical_request = '\n'.join([
            method, canonical_uri, canonical_query_string,
            canonical_headers_str, signed_headers_str, payload_hash,
        ])

        algorithm = 'AWS4-HMAC-SHA256'
        credential_scope = f"{date}/{region}/{service}/aws4_request"
        canonical_request_hash = hashlib.sha256(canonical_request.encode('utf-8')).hexdigest()

        amz_date = None
        for k, v in headers.items():
            if k.lower() == 'x-amz-date':
                amz_date = v
                break

        if not amz_date:
            # Presigned requests carry the timestamp as a query param, not a header.
            for k, v in query_params.items():
                if k.lower() == 'x-amz-date':
                    amz_date = str(v)
                    break

        if not amz_date:
            logger.warning("Missing x-amz-date in headers and query params")
            return False

        string_to_sign = '\n'.join([
            algorithm, amz_date, credential_scope, canonical_request_hash,
        ])

        k_signing = _signing_key(secret_key, date, region, service)

        calculated_signature = hmac.new(
            k_signing, string_to_sign.encode('utf-8'), hashlib.sha256,
        ).hexdigest()

        return hmac.compare_digest(calculated_signature, provided_signature)

    except Exception as e:
        logger.error(f"Error verifying signature: {e}", exc_info=True)
        return False
