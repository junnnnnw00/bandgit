"""S3-compatible object storage client (Cloudflare R2, AWS S3, Backblaze B2, MinIO)
plus a LocalDirObjectStore for offline/local testing.

Implemented with pure Python stdlib (`urllib.request`, `hmac`, `hashlib`) using
AWS Signature Version 4 — zero external SDK bloat (`boto3` not required!).
"""

from __future__ import annotations

import datetime
import hashlib
import hmac
import os
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from abc import ABC, abstractmethod
from pathlib import Path

from ..config import RemoteConfig
from .credentials import S3Credentials, load_s3_credentials


class ObjectStore(ABC):
    """Abstract content-addressed chunk backend."""

    @abstractmethod
    def exists(self, chunk_id: str) -> bool:
        ...

    @abstractmethod
    def put(self, chunk_id: str, data: bytes) -> None:
        ...

    @abstractmethod
    def get(self, chunk_id: str) -> bytes:
        ...

    @abstractmethod
    def list_chunks(self) -> set[str]:
        ...


class LocalDirObjectStore(ObjectStore):
    """Filesystem-backed object store for local NAS, external drives, or offline tests."""

    def __init__(self, root: Path, prefix: str = "chunks") -> None:
        self.base = Path(root).expanduser().resolve() / prefix
        self.base.mkdir(parents=True, exist_ok=True)

    def _path(self, chunk_id: str) -> Path:
        return self.base / chunk_id[:2] / chunk_id

    def exists(self, chunk_id: str) -> bool:
        return self._path(chunk_id).is_file()

    def put(self, chunk_id: str, data: bytes) -> None:
        target = self._path(chunk_id)
        if target.is_file():
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".put_", dir=str(target.parent))
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.replace(tmp, target)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def get(self, chunk_id: str) -> bytes:
        target = self._path(chunk_id)
        if not target.is_file():
            raise FileNotFoundError(f"Chunk not found in remote store: {chunk_id}")
        return target.read_bytes()

    def list_chunks(self) -> set[str]:
        result: set[str] = set()
        if not self.base.is_dir():
            return result
        for sub in self.base.iterdir():
            if sub.is_dir() and len(sub.name) == 2:
                for f in sub.iterdir():
                    if f.is_file() and not f.name.startswith(".put_"):
                        result.add(f.name)
        return result


class S3ObjectStore(ObjectStore):
    """Minimal, rock-solid AWS SigV4 client for S3-compatible object stores (Cloudflare R2, S3, B2, MinIO).

    Uses path-style addressing (`{endpoint}/{bucket}/{prefix}/{aa}/{chunk_id}`),
    which is universally supported by Cloudflare R2, MinIO, Backblaze B2, and S3.
    """

    def __init__(
        self,
        endpoint: str,
        bucket: str,
        credentials: S3Credentials,
        region: str = "auto",
        prefix: str = "chunks",
        timeout: int = 60,
    ) -> None:
        self.endpoint = endpoint.rstrip("/")
        if not self.endpoint.startswith(("http://", "https://")):
            self.endpoint = "https://" + self.endpoint
        self.bucket = bucket.strip("/")
        self.creds = credentials
        self.region = region or "auto"
        self.prefix = prefix.strip("/")
        self.timeout = timeout

    def _object_key(self, chunk_id: str) -> str:
        if self.prefix:
            return f"{self.prefix}/{chunk_id[:2]}/{chunk_id}"
        return f"{chunk_id[:2]}/{chunk_id}"

    def _sign_request(
        self,
        method: str,
        path: str,
        query: dict[str, str] | None = None,
        payload: bytes = b"",
        content_type: str | None = None,
    ) -> urllib.request.Request:
        parsed = urllib.parse.urlparse(self.endpoint)
        host = parsed.netloc
        now = datetime.datetime.now(datetime.timezone.utc)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = now.strftime("%Y%m%d")

        canonical_uri = urllib.parse.quote(path, safe="/-_.~")
        query_items = sorted((query or {}).items())
        canonical_querystring = "&".join(
            f"{urllib.parse.quote(k, safe='-_.~')}={urllib.parse.quote(v, safe='-_.~')}"
            for k, v in query_items
        )
        payload_hash = hashlib.sha256(payload).hexdigest()

        headers: dict[str, str] = {
            "host": host,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
        }
        if self.creds.session_token:
            headers["x-amz-security-token"] = self.creds.session_token
        if content_type:
            headers["content-type"] = content_type

        sorted_header_keys = sorted(headers.keys())
        canonical_headers = "".join(f"{k}:{headers[k]}\n" for k in sorted_header_keys)
        signed_headers = ";".join(sorted_header_keys)

        canonical_request = "\n".join(
            [
                method,
                canonical_uri,
                canonical_querystring,
                canonical_headers,
                signed_headers,
                payload_hash,
            ]
        )
        algorithm = "AWS4-HMAC-SHA256"
        credential_scope = f"{date_stamp}/{self.region}/s3/aws4_request"
        string_to_sign = "\n".join(
            [
                algorithm,
                amz_date,
                credential_scope,
                hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
            ]
        )

        signing_key = _get_signature_key(
            self.creds.secret_access_key, date_stamp, self.region, "s3"
        )
        signature = hmac.new(
            signing_key, string_to_sign.encode("utf-8"), hashlib.sha256
        ).hexdigest()

        auth_header = (
            f"{algorithm} Credential={self.creds.access_key_id}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        )

        url = f"{self.endpoint}{canonical_uri}"
        if canonical_querystring:
            url = f"{url}?{canonical_querystring}"

        req = urllib.request.Request(
            url,
            data=payload if method in ("PUT", "POST") else None,
            method=method,
        )
        for k, v in headers.items():
            if k != "host":
                req.add_header(k, v)
        req.add_header("Authorization", auth_header)
        return req

    def exists(self, chunk_id: str) -> bool:
        path = f"/{self.bucket}/{self._object_key(chunk_id)}"
        req = self._sign_request("HEAD", path)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return 200 <= resp.status < 300
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return False
            raise RuntimeError(f"S3 HEAD failed ({e.code}): {e.reason}") from e

    def put(self, chunk_id: str, data: bytes) -> None:
        path = f"/{self.bucket}/{self._object_key(chunk_id)}"
        req = self._sign_request(
            "PUT", path, payload=data, content_type="application/octet-stream"
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout):
                return
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="ignore")[:300]
            raise RuntimeError(f"S3 PUT failed ({e.code}): {body}") from e

    def get(self, chunk_id: str) -> bytes:
        path = f"/{self.bucket}/{self._object_key(chunk_id)}"
        req = self._sign_request("GET", path)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise FileNotFoundError(f"Remote chunk not found: {chunk_id}") from e
            body = e.read().decode("utf-8", errors="ignore")[:300]
            raise RuntimeError(f"S3 GET failed ({e.code}): {body}") from e

    def list_chunks(self) -> set[str]:
        chunks: set[str] = set()
        token: str | None = None
        prefix = f"{self.prefix}/" if self.prefix else ""
        while True:
            q: dict[str, str] = {"list-type": "2"}
            if prefix:
                q["prefix"] = prefix
            if token:
                q["continuation-token"] = token
            req = self._sign_request("GET", f"/{self.bucket}", query=q)
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                xml_bytes = resp.read()
            root = ET.fromstring(xml_bytes)
            ns = {"s3": root.tag.split("}")[0].strip("{")} if "}" in root.tag else {}
            key_xpath = ".//s3:Contents/s3:Key" if ns else ".//Contents/Key"
            for el in root.findall(key_xpath, ns):
                if el.text:
                    leaf = el.text.rsplit("/", 1)[-1]
                    if len(leaf) == 64:
                        chunks.add(leaf)
            trunc_xpath = ".//s3:IsTruncated" if ns else ".//IsTruncated"
            tok_xpath = ".//s3:NextContinuationToken" if ns else ".//NextContinuationToken"
            trunc_el = root.find(trunc_xpath, ns)
            if trunc_el is not None and (trunc_el.text or "").lower() == "true":
                tok_el = root.find(tok_xpath, ns)
                token = tok_el.text if tok_el is not None else None
                if not token:
                    break
            else:
                break
        return chunks


def _sign(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _get_signature_key(key: str, date_stamp: str, region: str, service: str) -> bytes:
    k_date = _sign(("AWS4" + key).encode("utf-8"), date_stamp)
    k_region = _sign(k_date, region)
    k_service = _sign(k_region, service)
    return _sign(k_service, "aws4_request")


def build_object_store(remote: RemoteConfig) -> ObjectStore:
    """Instantiate the configured remote ObjectStore from `RemoteConfig` + Keychain/env."""
    stype = (remote.storage_type or "").lower()
    if stype == "local":
        if not remote.local_storage_path:
            raise ValueError("Remote local_storage_path is not configured.")
        return LocalDirObjectStore(Path(remote.local_storage_path), prefix=remote.s3_prefix or "chunks")

    if stype == "s3":
        if not remote.s3_endpoint or not remote.s3_bucket:
            raise ValueError(
                "S3/R2 remote requires s3_endpoint and s3_bucket. "
                "Configure with `bandgit remote set --s3-endpoint ... --s3-bucket ...`."
            )
        creds = load_s3_credentials()
        if creds is None:
            raise PermissionError(
                "No S3/R2 credentials found in environment variables "
                "(BANDGIT_S3_ACCESS_KEY_ID / BANDGIT_S3_SECRET_ACCESS_KEY) "
                "or macOS Keychain (`bandgit auth set-s3`)."
            )
        return S3ObjectStore(
            endpoint=remote.s3_endpoint,
            bucket=remote.s3_bucket,
            credentials=creds,
            region=remote.s3_region or "auto",
            prefix=remote.s3_prefix or "chunks",
        )

    raise ValueError(
        "No cloud object store configured. Run `bandgit remote set` to attach "
        "Cloudflare R2 / S3 or a local folder remote."
    )
