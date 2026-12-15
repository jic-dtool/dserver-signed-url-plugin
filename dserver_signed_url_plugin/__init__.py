"""dserver plugin for generating signed URLs for dataset access."""

try:
    from importlib.metadata import version, PackageNotFoundError
except ModuleNotFoundError:
    from importlib_metadata import version, PackageNotFoundError

try:
    __version__ = version(__name__)
except PackageNotFoundError:
    # package is not installed
    pass

import json
import logging
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote

import click
import dtoolcore
import dtoolcore.utils

from botocore.exceptions import ClientError

from flask import abort, current_app, jsonify
from flask.cli import AppGroup
from flask_smorest import Blueprint
from flask_smorest import abort as smorest_abort

from dservercore import ExtensionABC, sql_db
try:
    from dservercore.signatures import sign_for_uploader
except ImportError:  # dservercore without signatures
    sign_for_uploader = None
from dservercore.utils import (
    register_dataset,
    generate_dataset_info,
    dataset_uri_exists,
)
from dservercore.utils_auth import (
    jwt_required,
    get_jwt_identity,
    may_search,
    may_register,
)

from .config import Config, CONFIG_SECRETS_TO_OBFUSCATE
from .schemas import (
    SignedURLsResponseSchema,
    SignedItemURLResponseSchema,
    UploadRequestSchema,
    UploadURLsResponseSchema,
    UploadCompleteRequestSchema,
    UploadCompleteResponseSchema,
)
from .sql_models import PendingUpload


logger = logging.getLogger(__name__)


# Create the Flask-smorest blueprint
signed_url_bp = Blueprint(
    "signed-urls",
    __name__,
    url_prefix="/signed-urls",
    description="Endpoints for generating signed URLs for dataset access"
)

# Create CLI command group for pending upload management
pending_upload_cli = AppGroup(
    "pending_upload",
    help="Pending upload management commands."
)


@pending_upload_cli.command(name="list")
@click.option("--older-than", type=int, default=None,
              help="Only show uploads older than N hours")
def list_pending_uploads(older_than):
    """List all pending uploads."""
    query = PendingUpload.query

    if older_than is not None:
        cutoff = datetime.now(timezone.utc) - timedelta(hours=older_than)
        query = query.filter(PendingUpload.created_at < cutoff)

    pending = query.all()

    if not pending:
        click.echo("No pending uploads found.")
        return

    click.echo(f"Found {len(pending)} pending upload(s):\n")
    for p in pending:
        age = datetime.now(timezone.utc) - p.created_at.replace(tzinfo=timezone.utc)
        age_hours = age.total_seconds() / 3600
        click.echo(f"  UUID: {p.uuid}")
        click.echo(f"  Name: {p.name}")
        click.echo(f"  URI: {p.uri}")
        click.echo(f"  Creator: {p.creator_username}")
        click.echo(f"  Created: {p.created_at.isoformat()} ({age_hours:.1f} hours ago)")
        click.echo(f"  Items: {len(p.manifest.get('items', {}))}")
        click.echo()


@pending_upload_cli.command(name="cleanup")
@click.option("--older-than", type=int, required=True,
              help="Delete uploads older than N hours")
@click.option("--dry-run", is_flag=True,
              help="Show what would be deleted without actually deleting")
@click.option("--delete-storage", is_flag=True,
              help="Also delete the proto-dataset from storage")
def cleanup_pending_uploads(older_than, dry_run, delete_storage):
    """Clean up stale pending uploads.

    This removes pending upload records from the database. Optionally,
    it can also delete the associated proto-datasets from storage.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(hours=older_than)
    pending = PendingUpload.query.filter(PendingUpload.created_at < cutoff).all()

    if not pending:
        click.echo(f"No pending uploads older than {older_than} hours found.")
        return

    click.echo(f"Found {len(pending)} pending upload(s) older than {older_than} hours:")

    for p in pending:
        click.echo(f"  - {p.uuid} ({p.name})")

        if delete_storage and not dry_run:
            try:
                # Try to delete the proto-dataset from storage
                proto = dtoolcore.ProtoDataSet.from_uri(p.uri)
                # Note: dtoolcore doesn't have a delete method for proto-datasets
                # This would need storage-broker specific implementation
                click.secho(f"    Warning: Storage deletion not implemented", fg="yellow")
            except Exception as e:
                click.secho(f"    Warning: Could not access storage: {e}", fg="yellow")

    if dry_run:
        click.echo("\nDry run - no changes made.")
        return

    # Delete from database
    for p in pending:
        sql_db.session.delete(p)

    sql_db.session.commit()
    click.secho(f"\nDeleted {len(pending)} pending upload record(s) from database.", fg="green")


@pending_upload_cli.command(name="delete")
@click.argument("uuid")
@click.option("--delete-storage", is_flag=True,
              help="Also delete the proto-dataset from storage")
def delete_pending_upload(uuid, delete_storage):
    """Delete a specific pending upload by UUID."""
    pending = PendingUpload.query.filter_by(uuid=uuid).first()

    if pending is None:
        click.secho(f"No pending upload found with UUID: {uuid}", fg="red")
        return

    click.echo(f"Deleting pending upload:")
    click.echo(f"  UUID: {pending.uuid}")
    click.echo(f"  Name: {pending.name}")
    click.echo(f"  URI: {pending.uri}")

    if delete_storage:
        try:
            proto = dtoolcore.ProtoDataSet.from_uri(pending.uri)
            click.secho("  Warning: Storage deletion not implemented", fg="yellow")
        except Exception as e:
            click.secho(f"  Warning: Could not access storage: {e}", fg="yellow")

    sql_db.session.delete(pending)
    sql_db.session.commit()
    click.secho(f"\nDeleted pending upload record from database.", fg="green")


def _creator_fields(creator):
    """Return the administrative metadata keys naming the creator.

    The creator is the one the uploaded dataset names, if it names one.
    The server adds nothing of its own: the copy says what the dataset
    said. Naming a creator is a claim; a signature backs it.

    :param creator: ``creator`` of an upload request
    :returns: dictionary with the keys ``creator_scheme`` and
              ``creator_id``, or an empty dictionary
    """
    try:
        from dtoolcore.signature import CREATOR_KEYS, claim_fields
    except ImportError:  # dtoolcore without signatures
        return {}
    try:
        return claim_fields(*(creator.get(key) for key in CREATOR_KEYS))
    except ValueError:
        return {}


# What the answer to an upload tells about a signature the server added.
_SIGNATURE_KEYS = ("name", "role", "scheme", "subject", "issuer", "signed_at")


def _extract_base_uri(uri):
    """Extract base URI from dataset URI."""
    return uri.rsplit("/", 1)[0]


def _rewrite_url(url):
    """Rewrite URL if host rewriting is configured.

    This is used when dserver runs in a container and the internal
    hostname (e.g., 'minio') needs to be replaced with an externally
    accessible hostname (e.g., 'localhost').

    :param url: Original URL
    :returns: Rewritten URL (or original if no rewrite configured)
    """
    rewrite_config = Config.SIGNED_URL_HOST_REWRITE
    if not rewrite_config:
        return url

    # Format is "internal|external", e.g.
    # "http://minio:9000|http://localhost:9000"
    internal, sep, external = rewrite_config.partition('|')
    if not sep or not internal or not external:
        logger.warning(
            f"Invalid SIGNED_URL_HOST_REWRITE format: {rewrite_config!r} "
            f"(expected 'internal|external', e.g. "
            f"'http://minio:9000|http://localhost:9000')"
        )
        return url

    return url.replace(internal, external, 1)


def _rewrite_urls_dict(urls_dict):
    """Apply URL rewriting to all URLs in a dictionary.

    :param urls_dict: Dictionary potentially containing URL values
    :returns: Dictionary with rewritten URLs
    """
    result = {}
    for key, value in urls_dict.items():
        if isinstance(value, str) and ('://' in value):
            result[key] = _rewrite_url(value)
        elif isinstance(value, dict):
            result[key] = _rewrite_urls_dict(value)
        elif isinstance(value, list):
            result[key] = [
                _rewrite_url(v) if isinstance(v, str) and '://' in v else v
                for v in value
            ]
        else:
            result[key] = value
    return result


def _get_storage_broker(uri):
    """Get storage broker instance for a dataset URI.

    :param uri: Dataset URI
    :returns: Storage broker instance
    :raises: ValueError if broker doesn't support signing
    """
    try:
        dataset = dtoolcore.DataSet.from_uri(uri)
        storage_broker = dataset._storage_broker
    except Exception as e:
        logger.error(f"Failed to get storage broker for {uri}: {e}")
        raise ValueError(f"Cannot access dataset at {uri}: {e}")

    # Check if broker supports signing
    if not hasattr(storage_broker, 'generate_dataset_signed_urls'):
        raise ValueError(
            f"Storage broker {type(storage_broker).__name__} does not support "
            "signed URL generation"
        )

    return storage_broker


@signed_url_bp.route("/dataset/<path:uri>", methods=["GET"])
@signed_url_bp.response(200, SignedURLsResponseSchema)
@jwt_required()
def get_dataset_signed_urls(uri):
    """Get signed URLs for reading an entire dataset.

    Returns a set of time-limited signed URLs that can be used to download
    all components of a dataset (admin metadata, manifest, README, items,
    overlays, and annotations) without requiring direct storage backend
    credentials.
    """
    username = get_jwt_identity()
    uri = unquote(uri)
    base_uri = _extract_base_uri(uri)

    # Authorization check - user must have search permissions on base URI
    if not may_search(username, base_uri):
        logger.warning(
            f"User {username} denied access to signed URLs for {uri}: "
            "no search permission on base URI"
        )
        abort(403, description="You do not have search permission for this base URI. Please contact an administrator.")

    # Check dataset exists in dserver
    if not dataset_uri_exists(uri):
        logger.warning(f"Dataset not found in dserver: {uri}")
        abort(404, description="Dataset not found")

    # Get storage broker
    try:
        storage_broker = _get_storage_broker(uri)
    except ValueError as e:
        logger.error(f"Failed to get storage broker: {e}")
        abort(501, description=str(e))

    # Generate signed URLs
    expiry_seconds = Config.SIGNED_URL_READ_EXPIRY_SECONDS
    try:
        urls = storage_broker.generate_dataset_signed_urls(expiry_seconds)
    except Exception as e:
        logger.error(f"Failed to generate signed URLs for {uri}: {e}")
        abort(500, description=f"Failed to generate signed URLs: {e}")

    # Rewrite URLs if host rewriting is configured
    urls = _rewrite_urls_dict(urls)

    expiry_timestamp = (
        datetime.now(timezone.utc) + timedelta(seconds=expiry_seconds)
    ).isoformat()

    return {
        'uri': uri,
        'expiry_seconds': expiry_seconds,
        'expiry_timestamp': expiry_timestamp,
        **urls
    }


@signed_url_bp.route("/item/<path:uri>/<identifier>", methods=["GET"])
@signed_url_bp.response(200, SignedItemURLResponseSchema)
@jwt_required()
def get_item_signed_url(uri, identifier):
    """Get signed URL for a single dataset item.

    Returns a time-limited signed URL for downloading a specific item
    from a dataset. This is more efficient than getting URLs for the
    entire dataset when only one item is needed.
    """
    username = get_jwt_identity()
    uri = unquote(uri)
    base_uri = _extract_base_uri(uri)

    # Authorization check
    if not may_search(username, base_uri):
        logger.warning(
            f"User {username} denied access to signed URL for item {identifier} "
            f"in {uri}: no search permission on base URI"
        )
        abort(403, description="You do not have search permission for this base URI. Please contact an administrator.")

    # Check dataset exists
    if not dataset_uri_exists(uri):
        abort(404, description="Dataset not found")

    # Get storage broker
    try:
        storage_broker = _get_storage_broker(uri)
    except ValueError as e:
        abort(501, description=str(e))

    # Get manifest to verify item exists
    try:
        manifest = storage_broker.get_manifest()
    except Exception as e:
        logger.error(f"Failed to get manifest for {uri}: {e}")
        abort(500, description=f"Failed to get manifest: {e}")

    if identifier not in manifest.get('items', {}):
        abort(404, description=f"Item {identifier} not found in dataset")

    # Generate signed URL for the item
    expiry_seconds = Config.SIGNED_URL_READ_EXPIRY_SECONDS
    try:
        item_key = storage_broker.data_key_prefix + identifier
        url = storage_broker.generate_signed_read_url(item_key, expiry_seconds)
    except Exception as e:
        logger.error(f"Failed to generate signed URL for item {identifier}: {e}")
        abort(500, description=f"Failed to generate signed URL: {e}")

    # Rewrite URL if host rewriting is configured
    url = _rewrite_url(url)

    expiry_timestamp = (
        datetime.now(timezone.utc) + timedelta(seconds=expiry_seconds)
    ).isoformat()

    return {
        'uri': uri,
        'identifier': identifier,
        'expiry_seconds': expiry_seconds,
        'expiry_timestamp': expiry_timestamp,
        'url': url
    }


@signed_url_bp.route("/upload/<path:base_uri>", methods=["POST"])
@signed_url_bp.arguments(UploadRequestSchema)
@signed_url_bp.response(200, UploadURLsResponseSchema)
@jwt_required()
def get_upload_signed_urls(request_data, base_uri):
    """Get signed URLs for uploading a new dataset.

    The server creates a proto-dataset in storage and returns signed URLs
    for uploading README and items. The proto-dataset is not yet frozen,
    allowing detection of incomplete uploads.

    After uploading README and items, the client should call the upload-complete
    endpoint to freeze the dataset and trigger registration.

    Repeating the request for an unfinished upload of the same UUID to the
    same base URI resumes it: the pending upload record is refreshed and a
    fresh set of signed URLs is returned.
    """
    username = get_jwt_identity()
    base_uri = unquote(base_uri)

    # Authorization check - user must have register permissions
    if not may_register(username, base_uri):
        logger.warning(
            f"User {username} denied upload to {base_uri}: "
            "no register permission"
        )
        abort(403, description="You do not have register permission for this base URI. Please contact an administrator.")

    dataset_uuid = request_data['uuid']
    name = request_data['name']
    creator_username = request_data['creator_username']
    frozen_at = request_data['frozen_at']
    # A dataset keeps the time it was created at when it is copied to
    # dserver. Clients that do not send it get the time of the upload.
    created_at = request_data.get('created_at')
    if created_at is None:
        created_at = datetime.now(timezone.utc).timestamp()
    hash_function = request_data.get('hash_function', 'md5sum_hexdigest')
    items = request_data.get('items', [])
    tags = request_data.get('tags', [])
    annotations = request_data.get('annotations', {})
    overlays = request_data.get('overlays', {})
    creator = _creator_fields(request_data.get('creator') or {})

    # Item hashes are pinned into the signed upload URLs as Content-MD5 and
    # verified by the storage backend, which requires MD5 hashes
    if hash_function != 'md5sum_hexdigest':
        abort(400, description=(
            f"Unsupported hash function '{hash_function}'; "
            f"only 'md5sum_hexdigest' is supported"
        ))

    if not dtoolcore.utils.name_is_valid(name):
        abort(400, description=(
            f"Invalid dataset name '{name}'. Names may be up to 80 "
            f"characters long and contain only alphanumeric characters "
            f"and the special characters - _ ."
        ))

    # Generate dataset URI
    dataset_uri = f"{base_uri}/{dataset_uuid}"

    # Check if dataset already exists
    if dataset_uri_exists(dataset_uri):
        abort(409, description=f"Dataset {dataset_uuid} already exists at {base_uri}")

    # An unfinished upload of the same UUID to the same location may be
    # resumed; the same UUID pending at a different location is a conflict.
    pending_upload = PendingUpload.query.filter_by(uuid=dataset_uuid).first()
    if pending_upload is not None and pending_upload.uri != dataset_uri:
        abort(409, description=(
            f"A pending upload with UUID {dataset_uuid} already exists "
            f"at a different location"
        ))

    expiry_seconds = Config.SIGNED_URL_WRITE_EXPIRY_SECONDS

    try:
        # Build manifest with items (will be used when freezing)
        manifest_items = {}
        for item in items:
            relpath = item['relpath']
            identifier = dtoolcore.utils.generate_identifier(relpath)
            manifest_items[identifier] = {
                "relpath": relpath,
                "size_in_bytes": item['size_in_bytes'],
                "hash": item['hash'],
                "utc_timestamp": item['utc_timestamp'],
            }

        manifest = {
            "dtoolcore_version": dtoolcore.__version__,
            "hash_function": hash_function,
            "items": manifest_items,
        }

        proto_dataset = None
        if pending_upload is not None:
            # Resume an interrupted upload: reuse the existing proto-dataset
            try:
                proto_dataset = dtoolcore.ProtoDataSet.from_uri(dataset_uri)
                logger.info(f"Resuming pending upload for {dataset_uri}")
            except Exception:
                logger.warning(
                    f"Pending upload record exists for {dataset_uri} but the "
                    f"proto-dataset could not be loaded; recreating it"
                )

        if proto_dataset is None:
            # Create a proto-dataset (not frozen yet)
            # This allows us to detect incomplete uploads
            logger.debug(f"Creating proto-dataset {dataset_uri}")

            # Build admin metadata with the client-provided UUID
            admin_metadata = {
                "uuid": dataset_uuid,
                "dtoolcore_version": dtoolcore.__version__,
                "name": name,
                "type": "protodataset",
                "creator_username": creator_username,
                "created_at": created_at,
            }
            # The creator the uploaded dataset names, if any.
            admin_metadata.update(creator)

            # Create proto-dataset with custom admin metadata
            proto_dataset = dtoolcore.generate_proto_dataset(
                admin_metadata=admin_metadata,
                base_uri=base_uri,
            )
            proto_dataset.create()
            proto_dataset.put_readme("")  # Empty README, will be uploaded

        # Add tags to proto-dataset
        if tags:
            for tag in tags:
                proto_dataset.put_tag(tag)

        # Add annotations to proto-dataset
        if annotations:
            for ann_name, ann_value in annotations.items():
                proto_dataset.put_annotation(ann_name, ann_value)

        # Write overlays directly to storage; they are plain JSON objects
        # and do not interfere with freezing
        if overlays:
            for overlay_name, overlay in overlays.items():
                proto_dataset._storage_broker.put_overlay(overlay_name, overlay)

        # Store pending upload in database for use when freezing
        if pending_upload is None:
            pending_upload = PendingUpload(
                uuid=dataset_uuid,
                uri=proto_dataset.uri,
                base_uri=base_uri,
                name=name,
                creator_username=creator_username,
                frozen_at=frozen_at,
                manifest=manifest,
            )
            sql_db.session.add(pending_upload)
        else:
            pending_upload.name = name
            pending_upload.creator_username = creator_username
            pending_upload.frozen_at = frozen_at
            pending_upload.manifest = manifest
            pending_upload.created_at = datetime.now(timezone.utc)
        sql_db.session.commit()

        # Get storage broker from the created proto-dataset to generate signed URLs
        storage_broker = proto_dataset._storage_broker

        # Generate signed URLs for README and items
        upload_urls = {
            'readme': storage_broker.generate_signed_write_url(
                storage_broker.get_readme_key(), expiry_seconds),
            'items': {}
        }

        # Generate URLs for each item. Where the storage broker supports it,
        # the item's object metadata and Content-MD5 are pinned into the
        # signature, so the storage backend itself rejects uploads whose
        # content does not match the claimed hash.
        for item in items:
            relpath = item['relpath']
            identifier = dtoolcore.utils.generate_identifier(relpath)
            if hasattr(storage_broker, 'generate_signed_item_write_url'):
                url, headers = storage_broker.generate_signed_item_write_url(
                    relpath, item['hash'], expiry_seconds)
            else:
                item_key = storage_broker.data_key_prefix + identifier
                url = storage_broker.generate_signed_write_url(
                    item_key, expiry_seconds)
                headers = {}
            upload_urls['items'][identifier] = {
                'url': url,
                'relpath': relpath,
                'headers': headers,
            }

    except dtoolcore.DtoolCoreInvalidNameError as e:
        logger.warning(f"Invalid name in upload request for {dataset_uri}: {e}")
        abort(400, description=str(e))
    except dtoolcore.DtoolCoreValueError as e:
        logger.warning(f"Invalid value in upload request for {dataset_uri}: {e}")
        abort(400, description=str(e))
    except ClientError as e:
        error_code = e.response.get('Error', {}).get('Code', 'Unknown')
        logger.error(
            f"Storage backend rejected upload request for {dataset_uri}: {e}"
        )
        smorest_abort(502, message=(
            f"The storage backend rejected the request ({error_code}). "
            f"The server's storage credentials may lack write permission "
            f"for this base URI. Please contact an administrator."
        ))
    except Exception as e:
        logger.error(f"Failed to process upload request for {dataset_uri}: {e}")
        abort(500, description=f"Failed to process upload request: {e}")

    # Rewrite URLs if host rewriting is configured
    upload_urls = _rewrite_urls_dict(upload_urls)

    expiry_timestamp = (
        datetime.now(timezone.utc) + timedelta(seconds=expiry_seconds)
    ).isoformat()

    return {
        'uuid': dataset_uuid,
        'uri': dataset_uri,
        'base_uri': base_uri,
        'expiry_seconds': expiry_seconds,
        'expiry_timestamp': expiry_timestamp,
        'upload_urls': upload_urls
    }


@signed_url_bp.route("/upload-complete", methods=["POST"])
@signed_url_bp.arguments(UploadCompleteRequestSchema)
@signed_url_bp.response(200, UploadCompleteResponseSchema)
@jwt_required()
def signal_upload_complete(request_data):
    """Signal that a dataset upload is complete.

    After uploading all dataset components using the signed URLs from
    the upload endpoint, call this endpoint to freeze the proto-dataset
    and trigger dataset registration in dserver.
    """
    username = get_jwt_identity()
    uri = request_data['uri']
    base_uri = _extract_base_uri(uri)

    # Extract UUID from URI
    dataset_uuid = uri.rsplit("/", 1)[-1]

    # Authorization check
    if not may_register(username, base_uri):
        logger.warning(
            f"User {username} denied upload-complete for {uri}: "
            "no register permission"
        )
        abort(403, description="You do not have register permission for this base URI. Please contact an administrator.")

    # Check if we have pending upload data for this UUID in the database
    pending_upload = PendingUpload.query.filter_by(uuid=dataset_uuid).first()
    if pending_upload is None:
        logger.warning(f"No pending upload found for {uri}")
        abort(400, description="No pending upload found for this dataset")

    # The pending upload must have been initiated for this exact URI;
    # otherwise a user with register permission elsewhere could hijack or
    # discard someone else's pending upload
    if pending_upload.uri != uri:
        logger.warning(
            f"Upload-complete URI mismatch: request for {uri}, but pending "
            f"upload {dataset_uuid} is registered for {pending_upload.uri}"
        )
        abort(409, description=(
            "Pending upload for this UUID was initiated for a different URI"
        ))

    manifest = pending_upload.manifest
    frozen_at = pending_upload.frozen_at

    # Load proto-dataset and freeze it
    try:
        proto_dataset = dtoolcore.ProtoDataSet.from_uri(uri)
    except dtoolcore.DtoolCoreTypeError as e:
        # Already frozen? Try loading as DataSet
        try:
            dataset = dtoolcore.DataSet.from_uri(uri)
            logger.info(f"Dataset {uri} already frozen, proceeding with registration")
        except Exception as inner_e:
            logger.warning(f"Upload complete but dataset invalid: {uri} - {e}")
            abort(400, description=f"Invalid or incomplete dataset: {e}")
    except Exception as e:
        logger.error(f"Failed to load proto-dataset {uri}: {e}")
        abort(400, description=f"Failed to load dataset: {e}")
    else:
        # Freeze the proto-dataset with the stored manifest
        try:
            proto_dataset.freeze_with_manifest(manifest, frozen_at=frozen_at)
            logger.debug(f"Froze proto-dataset {uri}")
        except ClientError as e:
            error_code = e.response.get('Error', {}).get('Code', 'Unknown')
            logger.error(f"Storage backend rejected freeze of {uri}: {e}")
            smorest_abort(502, message=(
                f"The storage backend rejected the request ({error_code}). "
                f"The server's storage credentials may lack write permission "
                f"for this base URI. Please contact an administrator."
            ))
        except dtoolcore.DtoolCoreFrozenDataSetError:
            # A concurrent upload-complete request froze the dataset after
            # this request loaded it. Proceed with registration, as when
            # loading finds an already frozen dataset.
            logger.info(
                f"Dataset {uri} was frozen by a concurrent request, "
                "proceeding with registration")
        except Exception as e:
            logger.error(f"Failed to freeze proto-dataset {uri}: {e}")
            abort(500, description=f"Failed to freeze dataset: {e}")

    # Load the frozen dataset
    try:
        dataset = dtoolcore.DataSet.from_uri(uri)
    except Exception as e:
        logger.error(f"Failed to load frozen dataset {uri}: {e}")
        abort(500, description=f"Failed to load frozen dataset: {e}")

    # Generate dataset info for registration
    try:
        dataset_info = generate_dataset_info(dataset, base_uri)
    except Exception as e:
        logger.error(f"Failed to generate dataset info for {uri}: {e}")
        abort(500, description=f"Failed to generate dataset info: {e}")

    # Register in dserver
    try:
        register_dataset(dataset_info)
    except Exception as e:
        logger.error(f"Failed to register dataset {uri}: {e}")
        abort(500, description=f"Failed to register dataset: {e}")

    # The user uploaded the dataset through this server, logged in. If the
    # dataset names the identity they logged in with as its creator, the
    # server signs it for them, and says so in the answer for the client to
    # tell the user. Best effort; the upload stands.
    signature = None
    if sign_for_uploader is not None:
        signed = sign_for_uploader(uri)
        if signed:
            signature = {key: signed.get(key) for key in _SIGNATURE_KEYS}

    # Clean up pending upload record from database. A concurrent request
    # may already have removed it, so delete by query: deleting the loaded
    # object would warn that it expected to delete a row and matched none.
    PendingUpload.query.filter_by(uuid=dataset_uuid).delete()
    sql_db.session.commit()

    logger.info(f"Successfully registered dataset from upload: {uri}")

    return {
        'uri': uri,
        'status': 'registered',
        'name': dataset.name,
        'uuid': dataset.uuid,
        'signature': signature,
    }


class SignedURLExtension(ExtensionABC):
    """dserver extension for generating signed URLs for dataset access.

    This extension allows dserver to act as a storage access delegate,
    generating time-limited signed URLs for S3, Azure, and other storage
    backends. Users can access datasets through dserver without requiring
    direct backend credentials.
    """

    def init_app(self, app):
        """Initialize the extension with the Flask app."""
        # Register configuration
        app.config.setdefault(
            'SIGNED_URL_READ_EXPIRY_SECONDS',
            Config.SIGNED_URL_READ_EXPIRY_SECONDS
        )
        app.config.setdefault(
            'SIGNED_URL_WRITE_EXPIRY_SECONDS',
            Config.SIGNED_URL_WRITE_EXPIRY_SECONDS
        )

        # Register CLI commands for pending upload management
        app.cli.add_command(pending_upload_cli)

        logger.info(
            f"SignedURLExtension initialized with read_expiry="
            f"{Config.SIGNED_URL_READ_EXPIRY_SECONDS}s, write_expiry="
            f"{Config.SIGNED_URL_WRITE_EXPIRY_SECONDS}s"
        )

    def register_dataset(self, dataset_info):
        """Called when a dataset is registered - no action needed."""
        pass

    def get_config(self):
        """Return initial Config object."""
        return Config

    def get_config_secrets_to_obfuscate(self):
        """Return config secrets never to be exposed clear text."""
        return CONFIG_SECRETS_TO_OBFUSCATE

    def get_blueprint(self):
        """Return the Flask blueprint for this extension."""
        return signed_url_bp
