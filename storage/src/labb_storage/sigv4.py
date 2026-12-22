"""AWS Signature Version 4, as S3 clients sign requests: in the Authorization header, or in the
query of a presigned URL. Each access key belongs to one bucket; `verify` says which, or raises.
Version 2 is taken for presigned URLs only (`AWSAccessKeyId`, `Signature`, `Expires`), as boto3
still presigns with it unless told otherwise.

The body is checked as the signature says: a SHA-256 of all of it (checked once it's all read), not
at all (UNSIGNED-PAYLOAD), or in `aws-chunked` pieces (STREAMING-…), each piece signed in turn after
the one before, starting from the request's own signature (`chunk_signature`).
"""

import base64
import hashlib
import hmac
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import quote, unquote

ALGORITHM = "AWS4-HMAC-SHA256"
# How far a request's time may be from ours
SKEW_SECONDS = 15 * 60
MAX_EXPIRES = 7 * 24 * 3600
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
HEADER = re.compile(r"AWS4-HMAC-SHA256\s+Credential=([^,\s]+)\s*,\s*SignedHeaders=([^,\s]+)\s*,\s*Signature=([0-9a-f]{64})\s*$")
SPACES = re.compile(r"\s+")


class AuthError(Exception):
    def __init__(self, code: str, message: str, status: int = 403):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


@dataclass
class Auth:
    access_key: str
    bucket: str
    signature: str
    scope: str
    amz_date: str
    signing_key: bytes
    # The x-amz-content-sha256 the request was signed with: a hex SHA-256, UNSIGNED-PAYLOAD or STREAMING-…
    payload: str

    def chunk_signature(self, previous: str, data: bytes) -> str:
        """What an aws-chunked piece's signature should be"""
        to_sign = "\n".join(["AWS4-HMAC-SHA256-PAYLOAD", self.amz_date, self.scope, previous, EMPTY_SHA256,
                             hashlib.sha256(data).hexdigest()])
        return hmac.new(self.signing_key, to_sign.encode(), hashlib.sha256).hexdigest()


def signing_key(secret: str, date: str, region: str, service: str) -> bytes:
    key = hmac.new(f"AWS4{secret}".encode(), date.encode(), hashlib.sha256).digest()
    for part in (region, service, "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    return key


def _encode(text: str) -> str:
    return quote(text, safe="-_.~")


def canonical_query(raw_query: str, leave_out: str | None = None) -> str:
    pairs = []
    for item in raw_query.split("&") if raw_query else []:
        name, _, value = item.partition("=")
        name, value = unquote(name), unquote(value)
        if name == leave_out:
            continue
        pairs.append((_encode(name), _encode(value)))
    return "&".join(f"{name}={value}" for name, value in sorted(pairs))


def canonical_headers(headers, signed: list[str]) -> str:
    lines = []
    for name in signed:
        values = headers.getlist(name)
        lines.append(f"{name}:{','.join(SPACES.sub(' ', v.strip()) for v in values)}\n")
    return "".join(lines)


def _signature(key: bytes, amz_date: str, scope: str, request: str) -> str:
    to_sign = "\n".join([ALGORITHM, amz_date, scope, hashlib.sha256(request.encode()).hexdigest()])
    return hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()


def _time(amz_date: str) -> datetime:
    try:
        return datetime.strptime(amz_date, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    except ValueError:
        raise AuthError("AccessDenied", "X-Amz-Date isn't a time like 20261217T120000Z", 403)


# The query's names a version 2 signature covers (botocore's HmacV1Auth.QSAOfInterest)
V2_QUERY = {"acl", "cors", "delete", "lifecycle", "location", "logging", "notification", "partNumber", "policy",
            "requestPayment", "restore", "tagging", "torrent", "uploadId", "uploads", "versionId", "versioning", "versions",
            "website", "response-cache-control", "response-content-disposition", "response-content-encoding",
            "response-content-language", "response-content-type", "response-expires"}


def _verify_v2(method: str, raw_path: str, raw_query: str, headers, query: dict, lookup, now: datetime) -> Auth:
    """A version 2 presigned URL: HMAC-SHA1 of the method, two headers, when it expires, the
    x-amz- headers and the path with the subresources it names"""
    try:
        expires = int(query.get("Expires", ""))
    except ValueError:
        raise AuthError("AccessDenied", "Expires must be a time in seconds", 403)
    if now.timestamp() > expires:
        raise AuthError("AccessDenied", "Request has expired")
    if expires - now.timestamp() > MAX_EXPIRES:
        raise AuthError("AccessDenied", "A presigned URL lasts a week at most")
    found = lookup(query.get("AWSAccessKeyId", ""))
    if found is None:
        raise AuthError("InvalidAccessKeyId", "The AWS Access Key Id you provided does not exist in our records.")
    bucket, secret = found
    pairs = sorted((unquote(name), unquote(value)) for name, _, value in (item.partition("=") for item in raw_query.split("&"))
                   if unquote(name) in V2_QUERY)
    resource = raw_path + ("?" + "&".join(f"{n}={v}" if v else n for n, v in pairs) if pairs else "")
    amz = "".join(f"{name}:{headers[name].strip()}\n" for name in sorted(h for h in headers if h.startswith("x-amz-")))
    to_sign = f"{method}\n{headers.get('content-md5', '')}\n{headers.get('content-type', '')}\n{expires}\n{amz}{resource}"
    worked_out = base64.b64encode(hmac.new(secret.encode(), to_sign.encode(), hashlib.sha1).digest()).decode()
    if not hmac.compare_digest(worked_out, query.get("Signature", "")):
        raise AuthError("SignatureDoesNotMatch",
                        "The request signature we calculated does not match the signature you provided. Check your key and signing method.")
    return Auth(query["AWSAccessKeyId"], bucket, "", "", "", b"", "UNSIGNED-PAYLOAD")


def verify(method: str, raw_path: str, raw_query: str, headers, query: dict, lookup, now: datetime | None = None) -> Auth:
    """Who signed the request, if they did. `lookup(access_key)` gives (bucket, secret) or None."""
    now = now or datetime.now(UTC)
    if "AWSAccessKeyId" in query and "Signature" in query and "authorization" not in headers:
        return _verify_v2(method, raw_path, raw_query, headers, query, lookup, now)
    presigned = "X-Amz-Signature" in query
    if presigned:
        if query.get("X-Amz-Algorithm") != ALGORITHM:
            raise AuthError("AuthorizationQueryParametersError", "X-Amz-Algorithm must be AWS4-HMAC-SHA256", 400)
        credential, signed, given = query.get("X-Amz-Credential", ""), query.get("X-Amz-SignedHeaders", ""), query["X-Amz-Signature"]
        amz_date = query.get("X-Amz-Date", "")
        payload = query.get("X-Amz-Content-Sha256") or "UNSIGNED-PAYLOAD"
        try:
            expires = int(query.get("X-Amz-Expires", ""))
        except ValueError:
            raise AuthError("AuthorizationQueryParametersError", "X-Amz-Expires must be a number of seconds", 400)
        if not 1 <= expires <= MAX_EXPIRES:
            raise AuthError("AuthorizationQueryParametersError", "X-Amz-Expires must be 1 to 604800 seconds", 400)
        if (now - _time(amz_date)).total_seconds() > expires:
            raise AuthError("AccessDenied", "Request has expired")
        if (_time(amz_date) - now).total_seconds() > SKEW_SECONDS:
            raise AuthError("RequestTimeTooSkewed", "The difference between the request time and the server's time is too large")
    else:
        header = headers.get("authorization", "")
        if not header:
            raise AuthError("AccessDenied", "Access Denied: requests must be signed (AWS Signature Version 4)")
        found = HEADER.match(header)
        if not found:
            raise AuthError("AuthorizationHeaderMalformed", "The authorization header is malformed; only AWS4-HMAC-SHA256 is taken", 400)
        credential, signed, given = found.groups()
        amz_date = headers.get("x-amz-date", "")
        payload = headers.get("x-amz-content-sha256", "")
        if not payload:
            raise AuthError("InvalidRequest", "Missing required header for this request: x-amz-content-sha256", 400)
        if abs((now - _time(amz_date)).total_seconds()) > SKEW_SECONDS:
            raise AuthError("RequestTimeTooSkewed", "The difference between the request time and the server's time is too large")
    parts = credential.split("/")
    if len(parts) != 5 or parts[3] != "s3" or parts[4] != "aws4_request" or parts[1] != amz_date[:8]:
        raise AuthError("AuthorizationHeaderMalformed", "The credential's scope isn't <key>/<date>/<region>/s3/aws4_request", 400)
    access_key, date, region, service, _ = parts
    found = lookup(access_key)
    if found is None:
        raise AuthError("InvalidAccessKeyId", "The AWS Access Key Id you provided does not exist in our records.")
    bucket, secret = found
    signed_list = signed.split(";")
    if "host" not in signed_list:
        raise AuthError("AccessDenied", "The Host header must be signed")
    key = signing_key(secret, date, region, service)
    scope = "/".join(parts[1:])
    query_text = canonical_query(raw_query, "X-Amz-Signature" if presigned else None)
    header_text = canonical_headers(headers, signed_list)
    # The path as it came; and as clients that encode differently would have written it
    for path in dict.fromkeys([raw_path, quote(unquote(raw_path), safe="/~")]):
        request = "\n".join([method, path, query_text, header_text, signed, payload])
        if hmac.compare_digest(_signature(key, amz_date, scope, request), given):
            return Auth(access_key, bucket, given, scope, amz_date, key, payload)
    raise AuthError("SignatureDoesNotMatch",
                    "The request signature we calculated does not match the signature you provided. Check your key and signing method.")
