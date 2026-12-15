Changelog
=========

All notable changes to this project will be documented in this file.

The format is based on `Keep a Changelog <https://keepachangelog.com/en/1.0.0/>`_,
and this project adheres to `Semantic Versioning <https://semver.org/spec/v2.0.0.html>`_.


[Unreleased]
------------

Added
~~~~~

- The creator a dataset names (``creator_scheme`` and ``creator_id`` of the
  administrative metadata, see ``dtoolcore.signature``) is taken from the
  upload request (``creator``) and written to the proto dataset, so that it
  survives copying a dataset to dserver
- After an upload, the server signs the dataset for the user who uploaded it
  if the dataset names the identity they logged in with as its creator
  (needs a dservercore with signatures and a token generator that knows the
  identity of the user). The answer to ``upload-complete`` tells about the
  ``signature``, for the client to tell the user. A dataset that names
  another creator, or none, is not signed
- The server adds nothing to the administrative metadata of an uploaded
  dataset, and does not write it after freezing


Fixed
~~~~~

- A dataset uploaded through dserver keeps the time it was created at
  (``created_at`` of the upload request) instead of getting the time of the
  upload


[0.1.0] - 2026-11-30
--------------------

First release of the dserver signed URL plugin. dserver hands out
time-limited signed URLs for the storage backend, so users can read and
upload datasets without backend credentials. Access is controlled by
dserver's base URI permissions.

Added
~~~~~

- Read routes (require search permission on the base URI):

  - ``GET /signed-urls/dataset/<uri>`` - signed URLs for admin metadata,
    manifest, README, items, overlays and annotations, plus the tags
  - ``GET /signed-urls/item/<uri>/<identifier>`` - signed URL for one item

- Upload routes (require register permission on the base URI):

  - ``POST /signed-urls/upload/<base_uri>`` - the client sends the dataset
    metadata (UUID, name, creator, frozen-at time, items with size, hash
    and timestamp, tags, annotations, overlays). The server creates a
    proto-dataset, writes tags, annotations and overlays itself and returns
    signed URLs for the README and the items
  - ``POST /signed-urls/upload-complete`` - checks that README and all
    items are present, freezes the dataset with the client's manifest and
    registers it in dserver

- Item uploads are checked by the storage backend: where the storage broker
  supports it (``dtool-s3``), each item URL pins the item's MD5 as
  ``Content-MD5``; the client must send the returned ``headers`` with its
  ``PUT``. Only the ``md5sum_hexdigest`` hash function is accepted
- Interrupted uploads can be resumed: repeating the upload request for the
  same UUID and base URI returns fresh URLs. The same UUID at a different
  location, an existing dataset, or an ``upload-complete`` for a URI other
  than the one the upload was started for are rejected with ``409``
- Invalid dataset names are rejected with ``400``
- Concurrent ``upload-complete`` requests for the same dataset are handled:
  a dataset frozen in the meantime is treated as frozen and registered
- Storage backend errors on server-side writes (e.g. ``AccessDenied``
  because dserver's storage credentials lack write permission) return
  ``502 Bad Gateway`` with an explanatory message; backends without signing
  support return ``501``
- Pending uploads are stored in a ``pending_upload`` table in the dserver
  SQL database; run ``flask db migrate`` and ``flask db upgrade`` after
  installing the plugin
- ``flask pending_upload`` commands: ``list``, ``cleanup --older-than
  <hours>`` (with ``--dry-run``) and ``delete <uuid>``
- Configuration (environment variables):

  - ``SIGNED_URL_READ_EXPIRY_SECONDS`` - lifetime of read URLs
    (default: 3600)
  - ``SIGNED_URL_WRITE_EXPIRY_SECONDS`` - lifetime of upload URLs
    (default: 14400)
  - ``SIGNED_URL_HOST_REWRITE`` - optional ``internal|external`` base URL
    pair, e.g. ``http://minio:9000|http://localhost:9000``, to rewrite the
    host of returned URLs when dserver reaches storage under an internal
    hostname

  Storage credentials come from the usual dtool storage broker
  configuration (e.g. ``DTOOL_S3_ENDPOINT_<bucket>``)

Dependencies
~~~~~~~~~~~~

- Python 3.10 or later
- ``dtoolcore>=3.20.0`` (``freeze_with_manifest``,
  ``DtoolCoreFrozenDataSetError``)
- ``dtool-s3>=0.15.0`` (signed URL support)
- ``dservercore>0.18.0``
- Optional ``azure`` extra (``dtool-azure``) for Azure Blob Storage
