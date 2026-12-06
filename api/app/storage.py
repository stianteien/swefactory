"""Object storage for workspace file contents: any S3-compatible server (RustFS in the compose/k8s setup)."""
import logging
import os
import threading

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

log = logging.getLogger("storage")
CHUNK = 1 << 20


class S3Store:
    def __init__(self):
        self.bucket = os.environ.get("S3_BUCKET", "swefactory")
        self.client = boto3.client(
            "s3",
            endpoint_url=os.environ["S3_ENDPOINT"],
            aws_access_key_id=os.environ["S3_ACCESS_KEY"],
            aws_secret_access_key=os.environ["S3_SECRET_KEY"],
            region_name=os.environ.get("S3_REGION", "us-east-1"),
            config=Config(s3={"addressing_style": "path"}, signature_version="s3v4", retries={"max_attempts": 3}),
        )

    def ensure_bucket(self):
        try:
            self.client.head_bucket(Bucket=self.bucket)
        except ClientError:
            self.client.create_bucket(Bucket=self.bucket)

    def put(self, key: str, data: bytes):
        try:
            self.client.put_object(Bucket=self.bucket, Key=key, Body=data)
        except ClientError as e:
            if e.response["Error"]["Code"] != "NoSuchBucket":
                raise
            self.ensure_bucket()
            self.client.put_object(Bucket=self.bucket, Key=key, Body=data)

    def delete(self, key: str):
        self.client.delete_object(Bucket=self.bucket, Key=key)

    def stream(self, key: str):
        """Chunks of the object, read lazily."""
        yield from self.client.get_object(Bucket=self.bucket, Key=key)["Body"].iter_chunks(CHUNK)


class MemoryStore:
    """Same interface, in a dict: for tests."""

    def __init__(self):
        self.objects: dict[str, bytes] = {}

    def ensure_bucket(self):
        pass

    def put(self, key: str, data: bytes):
        self.objects[key] = data

    def delete(self, key: str):
        self.objects.pop(key, None)

    def stream(self, key: str):
        yield self.objects[key]


_store = None
_lock = threading.Lock()


def store():
    global _store
    with _lock:
        if _store is None:
            if not os.environ.get("S3_ENDPOINT"):
                raise RuntimeError("S3_ENDPOINT is not set: file storage is not configured")
            _store = S3Store()
        return _store


def set_store(s):
    global _store
    _store = s


def ensure_ready():
    """Best effort at startup; a store that isn't up yet is retried on first use."""
    try:
        store().ensure_bucket()
    except Exception as e:  # noqa: BLE001
        log.warning("object storage not ready yet: %s", e)
