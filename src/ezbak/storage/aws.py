"""AWS service class for managing S3 bucket operations."""

from contextlib import closing
from pathlib import Path

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from loguru import logger

from ezbak.config import S3ServerSideEncryption
from ezbak.exceptions import StorageInitError
from ezbak.logging import escape_control_chars


def is_missing_object_error(error: ClientError) -> bool:
    """Report whether a ClientError means the requested object does not exist.

    Use to branch "absent, expected" from real failures without a HEAD request
    before every GET. The code differs by operation: HEAD-based calls surface a
    bare "404" while GET surfaces "NoSuchKey".

    Args:
        error (ClientError): The error raised by the S3 call.

    Returns:
        bool: True when the error is a missing-object response.
    """
    return error.response.get("Error", {}).get("Code") in {"404", "NoSuchKey"}


class AWSService:
    """Manage file operations on Amazon S3 buckets with a reachability check at init."""

    def __init__(  # ruff:ignore[too-many-arguments]
        self,
        *,
        bucket_name: str,
        list_prefix: str,
        aws_access_key: str | None = None,
        aws_secret_key: str | None = None,
        bucket_path: str | None = None,
        region: str | None = None,
        endpoint_url: str | None = None,
        server_side_encryption: S3ServerSideEncryption | None = None,
        sse_kms_key_id: str | None = None,
    ) -> None:
        """Initialize the S3 client and validate that the bucket is reachable.

        Pass both `aws_access_key` and `aws_secret_key` to authenticate explicitly, or
        neither to defer to boto3's credential chain, which covers an EC2 instance profile,
        EKS IRSA, an ECS task role, `AWS_*` variables, and `~/.aws/credentials`. Use this
        class when you need file operations on a specific S3 bucket.

        Pass the backup set's name prefix as `list_prefix` so the reachability check lists
        only keys the set owns, which a per-set IAM policy that grants `s3:ListBucket`
        only on that prefix allows.

        Args:
            bucket_name (str): The target S3 bucket.
            list_prefix (str): Name prefix, relative to bucket_path, that the reachability
                check lists.
            aws_access_key (str | None): The AWS access key ID. None defers to boto3's
                credential chain. Defaults to None.
            aws_secret_key (str | None): The AWS secret access key. None defers to boto3's
                credential chain. Defaults to None.
            bucket_path (str | None): Key prefix within the bucket. Defaults to None.
            region (str | None): AWS region. None defers to boto3's standard resolution
                (AWS_REGION/AWS_DEFAULT_REGION/~/.aws/config). Defaults to None.
            endpoint_url (str | None): Custom S3 endpoint for S3-compatible storage such
                as MinIO. None uses the AWS default endpoint. Defaults to None.
            server_side_encryption (S3ServerSideEncryption | None): Encryption every upload
                requests. None sends no encryption headers, leaving objects to the bucket's
                default encryption. Defaults to None.
            sse_kms_key_id (str | None): KMS key for `aws:kms` uploads. None uses the AWS
                managed key. Defaults to None.

        Raises:
            StorageInitError: If no bucket name is given, exactly one of the two
                credentials is set, or the bucket cannot be accessed.
        """
        logger.debug("AWSService: Initializing")

        self.bucket_path = bucket_path or ""
        self.bucket = bucket_name
        # Same keys for put_object kwargs and upload_file ExtraArgs
        self._upload_args: dict[str, str] = {}
        if server_side_encryption:
            self._upload_args["ServerSideEncryption"] = server_side_encryption
        if sse_kms_key_id:
            self._upload_args["SSEKMSKeyId"] = sse_kms_key_id

        if not self.bucket:
            msg = "No S3 bucket name provided"
            logger.error(msg)
            raise StorageInitError(msg)

        # A blank value (common in .env templates) would reach boto3 as "" and be signed as
        # a real empty credential, so normalize to None to defer to boto3's own resolution.
        # Same reason region and endpoint_url are normalized below.
        access_key = aws_access_key or None
        secret_key = aws_secret_key or None
        region = region or None
        endpoint_url = endpoint_url or None

        # boto3.Session gates credential setup on any(), so unlike boto3.client it never
        # raises PartialCredentialsError; a half-set pair would silently become
        # Credentials(key, None) and fail much later at signing time.
        if bool(access_key) != bool(secret_key):
            present, missing = (
                ("aws_access_key", "aws_secret_key")
                if access_key
                else ("aws_secret_key", "aws_access_key")
            )
            msg = (
                f"{present} is set but {missing} is not; set both to use explicit "
                "credentials, or neither to use the ambient AWS credential chain"
            )
            logger.error(msg)
            raise StorageInitError(msg)

        # Construct inside the try: a malformed endpoint (e.g. a missing scheme) makes
        # boto3 raise ValueError, an unreadable ~/.aws/config raises ProfileNotFound, and an
        # unresolvable chain raises NoCredentialsError. All must surface as StorageInitError
        # so core.py records a failed storage location instead of escaping as a traceback.
        try:
            session = boto3.Session(
                aws_access_key_id=access_key,
                aws_secret_access_key=secret_key,
                region_name=region,
            )
            resolved = session.get_credentials()
            logger.info(f"S3 credentials resolved via '{resolved.method if resolved else 'none'}'")
            self.s3 = session.client(
                "s3",
                endpoint_url=endpoint_url,
                config=Config(retries={"max_attempts": 10, "mode": "standard"}),
            )
            # A prefixed listing, unlike HeadBucket, carries s3:prefix, so a policy that
            # grants s3:ListBucket only on this set's keys still authorizes the check.
            self.s3.list_objects_v2(
                Bucket=self.bucket, Prefix=self.build_full_key(list_prefix), MaxKeys=1
            )
        except (BotoCoreError, ClientError, ValueError) as e:
            msg = f"Cannot access S3 bucket '{self.bucket}': {e}"
            logger.error(msg)
            raise StorageInitError(msg) from e

    def build_full_key(self, key: str) -> str:
        """Build the full S3 key for a name relative to bucket_path.

        Always prepend bucket_path, even to a name that already starts with it, so every name
        maps to exactly one key and two names never share an object.

        Args:
            key (str): The object name, relative to bucket_path.

        Returns:
            str: The full S3 key, with bucket_path prepended when one is configured.
        """
        if not self.bucket_path:
            return key
        return f"{self.bucket_path.rstrip('/')}/{key}"

    def _relative_name(self, full_key: str) -> str:
        """Return the name relative to bucket_path for a key the bucket returned.

        The inverse of `build_full_key`, so every name this service returns can be passed
        back to it unchanged.

        Args:
            full_key (str): A full S3 key under bucket_path.

        Returns:
            str: The key with bucket_path removed.
        """
        return full_key.removeprefix(self.build_full_key(""))

    def delete_object(self, key: str) -> bool:
        """Delete a file from the configured S3 bucket.

        Remove a file from the S3 bucket by its key. Use this method when you need to clean up files from S3 storage or remove outdated backups. The method automatically handles bucket path prefixes and provides detailed logging of the deletion process.

        Args:
            key (str): The object name to delete, relative to bucket_path.

        Returns:
            bool: True if deletion succeeds. Botocore errors from the delete propagate to the caller.
        """
        full_key = self.build_full_key(key)

        logger.trace(f"S3: Attempting to delete {escape_control_chars(full_key)}")
        self.s3.delete_object(Bucket=self.bucket, Key=full_key)

        logger.trace(f"S3: Deleted {escape_control_chars(key)}")
        return True

    def delete_objects(self, keys: list[str]) -> list[str]:
        """Delete multiple files from the configured S3 bucket.

        Remove multiple files from the S3 bucket by their keys using batch deletion. Use this method when you need to efficiently delete multiple files at once, such as cleaning up multiple outdated backups or removing a batch of files. The method automatically handles bucket path prefixes and provides detailed logging of the deletion process.

        Args:
            keys (list[str]): Object names to delete, relative to bucket_path.

        Returns:
            list[str]: The names that were confirmed deleted, relative to bucket_path (empty if no keys were provided). Botocore errors from the delete propagate to the caller.

        Raises:
            ValueError: If the keys list contains more than 1000 items.
        """
        if not keys:
            logger.warning("S3: No keys provided for deletion")
            return []

        if len(keys) > 1000:  # ruff:ignore[magic-value-comparison]
            msg = "S3: Cannot delete more than 1000 objects at once"
            logger.error(msg)
            raise ValueError(msg)

        objects_to_delete = [{"Key": self.build_full_key(key)} for key in keys]
        logger.trace(f"S3: Attempting to delete {len(objects_to_delete)} objects")

        response = self.s3.delete_objects(
            Bucket=self.bucket,
            Delete={
                "Objects": objects_to_delete,
                "Quiet": False,  # Return info about deleted objects
            },
        )

        # Log successful deletions
        response_deleted_objects = response.get("Deleted", [])
        for obj in response_deleted_objects:
            logger.trace(f"S3: Deleted {escape_control_chars(obj['Key'])}")

        # Handle any errors that occurred during deletion
        errors = response.get("Errors", [])
        if errors:
            for error in errors:
                logger.error(
                    f"S3: Failed to delete '{escape_control_chars(error['Key'])}': {error['Code']} - {error['Message']}"
                )

        logger.trace(f"S3: Successfully deleted {len(response_deleted_objects)} objects")

        return [self._relative_name(str(obj["Key"])) for obj in response_deleted_objects]

    def get_object(self, key: str, destination: Path) -> Path:
        """Retrieve the contents of an object from the S3 bucket using boto3's managed transfer.

        Download a file from S3 to a local destination. Use this method when you need to retrieve files from S3 for local processing, backup restoration, or file analysis. The managed transfer downloads large objects with concurrent ranged requests and per-part retries, so a multi-gigabyte restore is not throttled by a single sequential stream. The method automatically handles bucket path prefixes.

        Args:
            key (str): The object name to retrieve, relative to bucket_path.
            destination (Path): The local path to save the object to.

        Returns:
            Path: The destination path where the object was saved. Botocore errors from the download propagate to the caller.
        """
        full_key = self.build_full_key(key)
        logger.trace(
            f"S3: Attempting to download '{escape_control_chars(full_key)}' to '{destination}'"
        )

        self.s3.download_file(Bucket=self.bucket, Key=full_key, Filename=str(destination))

        logger.trace(f"S3: Downloaded '{escape_control_chars(full_key)}' to '{destination}'")
        return destination

    def get_object_content(self, key: str, *, max_bytes: int) -> bytes:
        """Return the start of a small object's body, without staging it on disk.

        Use for tiny objects like checksum sidecars, where a download-to-file
        round trip buys nothing. Reading stops at `max_bytes`, so an object far
        larger than expected cannot exhaust memory. The method automatically
        handles bucket path prefixes.

        Args:
            key (str): The object name to read, relative to bucket_path.
            max_bytes (int): The most bytes to read from the body.

        Returns:
            bytes: Up to `max_bytes` bytes of the object body. Botocore errors from
                the read propagate to the caller.
        """
        full_key = self.build_full_key(key)
        logger.trace(f"S3: Attempting to read '{escape_control_chars(full_key)}'")
        response = self.s3.get_object(Bucket=self.bucket, Key=full_key)
        # Closing drops the rest of an oversized body instead of leaving it on the connection.
        with closing(response["Body"]) as body:
            content = body.read(max_bytes)
        logger.trace(f"S3: Read '{escape_control_chars(full_key)}' ({len(content)} bytes)")
        return content

    def list_objects(self, prefix: str = "") -> dict[str, int]:
        """List all objects in the configured S3 bucket that start with the specified prefix.

        Discover files in the S3 bucket that match a specific prefix pattern. Use this method when you need to enumerate files for backup management, cleanup operations, or to find specific file patterns. The method automatically handles bucket path prefixes and provides efficient pagination for large buckets.

        Args:
            prefix (str, optional): The name prefix to filter by, relative to bucket_path. If empty, return all objects under bucket_path.

        Returns:
            dict[str, int]: Each matching object name, relative to bucket_path, mapped to
                its size in bytes. Botocore errors propagate to the caller, so an empty
                result always means "no matching objects" and never "the listing failed".
        """
        full_prefix = self.build_full_key(prefix)
        object_sizes: dict[str, int] = {}

        logger.trace(f"S3: Attempting to list objects with prefix '{full_prefix}'")
        paginator = self.s3.get_paginator("list_objects_v2")
        pages = paginator.paginate(Bucket=self.bucket, Prefix=full_prefix)
        for page in pages:
            object_sizes.update(
                (self._relative_name(obj["Key"]), obj["Size"]) for obj in page.get("Contents", [])
            )

        logger.trace(f"S3: Listed {len(object_sizes)} objects with prefix '{full_prefix}'")
        return object_sizes

    def upload_content(self, *, content: str, name: str) -> bool:
        """Upload small in-memory content as an object, without staging it on disk.

        Use for tiny generated objects like checksum sidecars, where a write-to-disk
        round trip before the upload buys nothing.

        Args:
            content (str): The object body, stored UTF-8 encoded.
            name (str): The object name to write, relative to bucket_path.

        Returns:
            bool: True if upload succeeds. Botocore errors from the upload propagate to the caller.
        """
        full_name = self.build_full_key(name)
        self.s3.put_object(
            Bucket=self.bucket, Key=full_name, Body=content.encode(), **self._upload_args
        )
        logger.trace(f"S3: Uploaded '{name}' to '{full_name}'")
        return True

    def upload_object(self, file: Path, name: str) -> bool:
        """Upload a local file to the configured S3 bucket.

        Store a file from the local filesystem to the S3 bucket using the configured bucket path. Use this method when you need to store files in S3 for backup, sharing, or cloud storage purposes. The method automatically handles the bucket path prefix and provides detailed logging.

        Args:
            file (Path): The local file path to upload to S3.
            name (str): The object name to write, relative to bucket_path.

        Returns:
            bool: True if upload succeeds. Transfer errors from the upload (including
                boto3's S3UploadFailedError wrapping) propagate to the caller.
        """
        full_name = self.build_full_key(name)

        self.s3.upload_file(
            Filename=file, Bucket=self.bucket, Key=full_name, ExtraArgs=self._upload_args
        )

        logger.trace(f"S3: Uploaded '{name}' to '{full_name}'")
        return True
