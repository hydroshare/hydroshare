import base64
import copy
import hashlib
import hmac
import json
import uuid
import zlib
from urllib.parse import quote

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from api.database import engine
from api.routers.minio import router
from api.routers import minio
from api.sigv4 import verify_streaming_signature


app = FastAPI()
app.include_router(router)
client = TestClient(app)


def test_aws_crt_streaming_signature_vector():
    # AWS CRT test_chunked_signing.c: two chunks, final chunk, and signed trailers.
    auth = {
        "date": "20130524", "region": "us-east-1", "service": "s3",
        "signature": "4f232c4386841ef735655705268965c44a0e4690baa4adea153f7db9fa80a0a9",
    }
    headers = {"x-amz-date": "20130524T000000Z"}
    secret = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
    stream = {
        "chunks": [
            {"hash": hashlib.sha256(b"a" * 65536).hexdigest(),
             "signature": "ad80c730a21e5b8d04586a2213dd63b9a0e99e0e2307b0ade35a65485a288648"},
            {"hash": hashlib.sha256(b"a" * 1024).hexdigest(),
             "signature": "0055627c9e194cb4542bae2aa5492e3c1575bbb81b612b7d234b86a503ef5497"},
            {"hash": hashlib.sha256(b"").hexdigest(),
             "signature": "b6c6ea8a5354eaf15b3cb7646744f4275b71ea724fed81ceb9323e279d449df9"},
        ],
        "trailers": {"first": "1st", "second": "2nd", "third": "3rd"},
        "trailer_signature": "df5735bd9f3295cd9386572292562fefc93ba94e80a0a1ddcbd652c4e0a75e6c",
    }
    assert verify_streaming_signature(headers, {}, secret, auth, stream, True)
    for field in ("chunk", "signature", "terminal", "trailer", "trailer_signature"):
        changed = copy.deepcopy(stream)
        if field == "chunk":
            changed["chunks"][0]["hash"] = hashlib.sha256(b"changed").hexdigest()
        elif field == "signature":
            changed["chunks"][0]["signature"] = "0" * 64
        elif field == "terminal":
            changed["chunks"].pop()
        elif field == "trailer":
            changed["trailers"]["first"] = "changed"
        else:
            changed["trailer_signature"] = "0" * 64
        assert not verify_streaming_signature(headers, {}, secret, auth, changed, True), field


def test_signature_endpoint_verifies_signed_chunks(monkeypatch):
    secret = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
    monkeypatch.setattr(minio, "get_user_service_account_secrets_and_id", lambda key: [(secret, 42)])
    payload_hash = "STREAMING-AWS4-HMAC-SHA256-PAYLOAD"
    request = {
        "method": "PUT", "path": "/examplebucket/chunkObject.txt", "query_params": {},
        "headers": {
            "host": "s3.amazonaws.com", "content-encoding": "aws-chunked", "content-length": "66824",
            "x-amz-content-sha256": payload_hash, "x-amz-date": "20130524T000000Z",
            "x-amz-decoded-content-length": "66560", "x-amz-storage-class": "REDUCED_REDUNDANCY",
        },
        "payload_hash": payload_hash,
        "auth_info": {
            "access_key": "AKIAIOSFODNN7EXAMPLE",
            "date": "20130524", "region": "us-east-1", "service": "s3",
            "signed_headers": "content-encoding;content-length;host;x-amz-content-sha256;x-amz-date;"
                              "x-amz-decoded-content-length;x-amz-storage-class",
            "signature": "4f232c4386841ef735655705268965c44a0e4690baa4adea153f7db9fa80a0a9",
        },
        "streaming": {
            "chunks": [
                {"hash": hashlib.sha256(b"a" * 65536).hexdigest(),
                 "signature": "ad80c730a21e5b8d04586a2213dd63b9a0e99e0e2307b0ade35a65485a288648"},
                {"hash": hashlib.sha256(b"a" * 1024).hexdigest(),
                 "signature": "0055627c9e194cb4542bae2aa5492e3c1575bbb81b612b7d234b86a503ef5497"},
                {"hash": hashlib.sha256(b"").hexdigest(),
                 "signature": "b6c6ea8a5354eaf15b3cb7646744f4275b71ea724fed81ceb9323e279d449df9"},
            ],
            "trailers": {}, "trailer_signature": None,
        },
    }
    assert client.post("/verify-signature/", json=request).json() == {
        "allow": True, "user_id": 42, "streaming_verified": True,
    }
    without_stream = copy.deepcopy(request)
    del without_stream["streaming"]
    assert client.post("/verify-signature/", json=without_stream).json()["allow"] is False
    request["streaming"]["chunks"][0]["hash"] = hashlib.sha256(b"tampered").hexdigest()
    assert client.post("/verify-signature/", json=request).json()["allow"] is False


def test_signature_endpoint_verifies_signed_checksum_trailer(monkeypatch):
    secret = "example-test-secret"
    monkeypatch.setattr(minio, "get_user_service_account_secrets_and_id", lambda key: [(secret, 42)])
    method, path = "PUT", "/resource/file"
    headers = {"host": "localhost", "x-amz-date": "20260701T000000Z"}
    payload_hash = "STREAMING-AWS4-HMAC-SHA256-PAYLOAD-TRAILER"
    auth = _build_sigv4_auth_info(method, path, headers, {}, payload_hash, secret, "test")
    key = ("AWS4" + secret).encode()
    for part in ("20260701", "us-east-1", "s3", "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    scope = "20260701/us-east-1/s3/aws4_request"
    timestamp = headers["x-amz-date"]
    empty_hash = hashlib.sha256(b"").hexdigest()

    def sign(message):
        return hmac.new(key, message.encode(), hashlib.sha256).hexdigest()

    data_hash = hashlib.sha256(b"abcd").hexdigest()
    first = sign(f"AWS4-HMAC-SHA256-PAYLOAD\n{timestamp}\n{scope}\n{auth['signature']}\n{empty_hash}\n{data_hash}")
    terminal = sign(f"AWS4-HMAC-SHA256-PAYLOAD\n{timestamp}\n{scope}\n{first}\n{empty_hash}\n{empty_hash}")
    trailers = {"x-amz-checksum-crc32": "7YLNEQ=="}
    trailer_hash = hashlib.sha256(b"x-amz-checksum-crc32:7YLNEQ==\n").hexdigest()
    trailer_sig = sign(f"AWS4-HMAC-SHA256-TRAILER\n{timestamp}\n{scope}\n{terminal}\n{trailer_hash}")
    request = {
        "method": method, "path": path, "headers": headers, "query_params": {},
        "payload_hash": payload_hash, "auth_info": auth,
        "streaming": {"chunks": [{"hash": data_hash, "signature": first},
                                 {"hash": empty_hash, "signature": terminal}],
                      "trailers": trailers, "trailer_signature": trailer_sig},
    }
    assert client.post("/verify-signature/", json=request).json() == {
        "allow": True, "user_id": 42, "streaming_verified": True,
    }
    request["streaming"]["trailers"]["x-amz-checksum-crc32"] = "AAAAAAAA"
    assert client.post("/verify-signature/", json=request).json()["allow"] is False


def _encode_session_data(session_dict):
    payload = json.dumps(session_dict, separators=(",", ":")).encode("utf-8")
    compressed = zlib.compress(payload)
    b64 = base64.urlsafe_b64encode(compressed).decode("ascii").rstrip("=")
    return f".{b64}:1stub:signature-not-validated"


def _build_sigv4_auth_info(method, path, headers, query_params, payload_hash, secret_key, access_key):
    signed_headers = "host;x-amz-date"
    date = "20260701"
    region = "us-east-1"
    service = "s3"

    canonical_uri = quote(path, safe="/~")
    canonical_query_string = "&".join(
        f"{quote(k, safe='~')}={quote(str(v), safe='~')}" for k, v in sorted(query_params.items())
    )
    canonical_headers = f"host:{headers['host']}\nx-amz-date:{headers['x-amz-date']}\n"
    canonical_request = "\n".join(
        [method, canonical_uri, canonical_query_string, canonical_headers, signed_headers, payload_hash]
    )

    algorithm = "AWS4-HMAC-SHA256"
    credential_scope = f"{date}/{region}/{service}/aws4_request"
    canonical_request_hash = hashlib.sha256(canonical_request.encode("utf-8")).hexdigest()
    string_to_sign = "\n".join([algorithm, headers["x-amz-date"], credential_scope, canonical_request_hash])

    k_secret = ("AWS4" + secret_key).encode("utf-8")
    k_date = hmac.new(k_secret, date.encode("utf-8"), hashlib.sha256).digest()
    k_region = hmac.new(k_date, region.encode("utf-8"), hashlib.sha256).digest()
    k_service = hmac.new(k_region, service.encode("utf-8"), hashlib.sha256).digest()
    k_signing = hmac.new(k_service, b"aws4_request", hashlib.sha256).digest()
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    return {
        "access_key": access_key,
        "signature": signature,
        "signed_headers": signed_headers,
        "date": date,
        "region": region,
        "service": service,
    }


@pytest.fixture
def db_user():
    with engine.connect() as con:
        row = con.execute(
            text("SELECT id, username FROM auth_user WHERE username = 'user1' LIMIT 1")
        ).fetchone()
        if not row:
            row = con.execute(text("SELECT id, username FROM auth_user LIMIT 1")).fetchone()
    assert row is not None
    return int(row[0]), str(row[1])


@pytest.fixture
def created_rows():
    records = {"session_keys": [], "token_keys": []}
    yield records
    with engine.begin() as con:
        for session_key in records["session_keys"]:
            con.execute(
                text("DELETE FROM django_session WHERE session_key = :session_key"),
                {"session_key": session_key},
            )
        for token_key in records["token_keys"]:
            con.execute(text("DELETE FROM authtoken_token WHERE key = :token_key"), {"token_key": token_key})


def _insert_test_session(user_id, created_rows):
    session_key = uuid.uuid4().hex[:32]
    session_data = _encode_session_data({"_auth_user_id": str(user_id)})
    with engine.begin() as con:
        con.execute(
            text(
                """
                INSERT INTO django_session (session_key, session_data, expire_date)
                VALUES (:session_key, :session_data, NOW() + interval '1 day')
                """
            ),
            {"session_key": session_key, "session_data": session_data},
        )
    created_rows["session_keys"].append(session_key)
    return session_key


def _insert_test_service_token(user_id, created_rows):
    token_key = uuid.uuid4().hex
    with engine.begin() as con:
        con.execute(
            text(
                """
                INSERT INTO authtoken_token (key, created, user_id)
                VALUES (:token_key, NOW(), :user_id)
                """
            ),
            {"token_key": token_key, "user_id": user_id},
        )
    created_rows["token_keys"].append(token_key)
    return token_key


def test_verify_signature_missing_access_key():
    response = client.post(
        "/verify-signature/",
        json={
            "method": "GET",
            "path": "/hydroshare/resource",
            "headers": {},
            "query_params": {},
            "payload_hash": hashlib.sha256(b"").hexdigest(),
            "auth_info": {},
        },
    )

    assert response.status_code == 200
    assert response.json() == {"allow": False, "reason": "missing_access_key"}


def test_verify_signature_allows_valid_database_backed_signature(db_user, created_rows):
    user_id, username = db_user
    token_key = _insert_test_service_token(user_id, created_rows)
    access_key = f"{username}:{token_key}"

    method = "GET"
    path = "/hydroshare/resource"
    headers = {"host": "localhost", "x-amz-date": "20260701T000000Z"}
    query_params = {"x-id": "GetObject"}
    payload_hash = hashlib.sha256(b"").hexdigest()
    auth_info = _build_sigv4_auth_info(
        method=method,
        path=path,
        headers=headers,
        query_params=query_params,
        payload_hash=payload_hash,
        secret_key=token_key,
        access_key=access_key,
    )

    response = client.post(
        "/verify-signature/",
        json={
            "method": method,
            "path": path,
            "headers": headers,
            "query_params": query_params,
            "payload_hash": payload_hash,
            "auth_info": auth_info,
        },
    )

    assert response.status_code == 200
    assert response.json() == {"allow": True, "user_id": user_id}


def test_verify_signature_rejects_invalid_database_backed_signature(db_user, created_rows):
    user_id, username = db_user
    token_key = _insert_test_service_token(user_id, created_rows)
    access_key = f"{username}:{token_key}"

    method = "GET"
    path = "/hydroshare/resource"
    headers = {"host": "localhost", "x-amz-date": "20260701T000000Z"}
    query_params = {"x-id": "GetObject"}
    payload_hash = hashlib.sha256(b"").hexdigest()
    auth_info = _build_sigv4_auth_info(
        method=method,
        path=path,
        headers=headers,
        query_params=query_params,
        payload_hash=payload_hash,
        secret_key=token_key,
        access_key=access_key,
    )
    auth_info["signature"] = auth_info["signature"][:-1] + (
        "0" if auth_info["signature"][-1] != "0" else "1"
    )

    response = client.post(
        "/verify-signature/",
        json={
            "method": method,
            "path": path,
            "headers": headers,
            "query_params": query_params,
            "payload_hash": payload_hash,
            "auth_info": auth_info,
        },
    )

    assert response.status_code == 200
    assert response.json() == {"allow": False, "reason": "invalid_signature"}


def test_verify_csrf_rejects_invalid_token_format():
    response = client.post(
        "/verify-csrf/",
        json={
            "session_id": "abc",
            "csrf_token": "not-valid-***",
            "request_method": "GET",
            "request_headers": {},
        },
    )

    assert response.status_code == 200
    assert response.json() == {"allow": False, "reason": "invalid_csrf_token"}


def test_verify_csrf_rejects_invalid_session():
    response = client.post(
        "/verify-csrf/",
        json={
            "session_id": "missing-session",
            "csrf_token": "a" * 32,
            "request_method": "GET",
            "request_headers": {},
        },
    )

    assert response.status_code == 200
    assert response.json() == {"allow": False, "reason": "invalid_session"}


def test_verify_csrf_allows_safe_method_with_valid_db_session(db_user, created_rows):
    user_id, username = db_user
    session_key = _insert_test_session(user_id, created_rows)

    response = client.post(
        "/verify-csrf/",
        json={
            "session_id": session_key,
            "csrf_token": "a" * 32,
            "request_method": "GET",
            "request_headers": {},
        },
    )

    assert response.status_code == 200
    assert response.json() == {"allow": True, "user_id": user_id, "username": username}


def test_verify_csrf_rejects_missing_request_token_for_unsafe_method(db_user, created_rows):
    user_id, _ = db_user
    session_key = _insert_test_session(user_id, created_rows)

    response = client.post(
        "/verify-csrf/",
        json={
            "session_id": session_key,
            "csrf_token": "a" * 32,
            "request_method": "POST",
            "request_headers": {},
        },
    )

    assert response.status_code == 200
    assert response.json() == {"allow": False, "reason": "missing_csrf_token"}


def test_verify_csrf_rejects_mismatch_for_unsafe_method(db_user, created_rows):
    user_id, _ = db_user
    session_key = _insert_test_session(user_id, created_rows)

    response = client.post(
        "/verify-csrf/",
        json={
            "session_id": session_key,
            "csrf_token": "a" * 32,
            "request_method": "POST",
            "request_headers": {"x-csrftoken": "b" * 32},
        },
    )

    assert response.status_code == 200
    assert response.json() == {"allow": False, "reason": "csrf_token_mismatch"}


def test_verify_csrf_allows_matching_token_for_unsafe_method(db_user, created_rows):
    user_id, username = db_user
    session_key = _insert_test_session(user_id, created_rows)

    response = client.post(
        "/verify-csrf/",
        json={
            "session_id": session_key,
            "csrf_token": "a" * 32,
            "request_method": "POST",
            "request_headers": {"x-csrftoken": "a" * 32},
        },
    )

    assert response.status_code == 200
    assert response.json() == {"allow": True, "user_id": user_id, "username": username}
