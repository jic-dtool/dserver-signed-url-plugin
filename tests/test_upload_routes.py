"""Endpoint tests for POST /signed-urls/upload and upload-complete."""

from urllib.parse import quote

import pytest

from botocore.exceptions import ClientError

import dtoolcore

import dserver_signed_url_plugin as plugin
from dserver_signed_url_plugin.sql_models import PendingUpload

from .conftest import (
    BASE_URI,
    DATASET_URI,
    UUID,
    FakeDataset,
    FakeProtoDataset,
    auth_header,
    upload_request_body,
)

UPLOAD_ROUTE = f"/signed-urls/upload/{quote(BASE_URI, safe='')}"


@pytest.fixture
def upload_env(monkeypatch):
    """Patch dtoolcore and dservercore touchpoints for the upload path."""
    state = {"proto": None, "uri_exists": False}

    def fake_generate_proto_dataset(admin_metadata, base_uri, **kw):
        state["proto"] = FakeProtoDataset(
            f"{base_uri}/{admin_metadata['uuid']}", admin_metadata["uuid"])
        state["admin_metadata"] = admin_metadata
        return state["proto"]

    def fake_proto_from_uri(uri):
        if state.get("resumable_proto"):
            return state["resumable_proto"]
        raise dtoolcore.DtoolCoreTypeError("no proto dataset")

    monkeypatch.setattr(
        dtoolcore, "generate_proto_dataset", fake_generate_proto_dataset)
    monkeypatch.setattr(
        dtoolcore.ProtoDataSet, "from_uri", staticmethod(fake_proto_from_uri))
    monkeypatch.setattr(
        plugin, "dataset_uri_exists", lambda uri: state["uri_exists"])
    return state


def test_upload_requires_register_permission(client, sleepy_token, upload_env):
    response = client.post(
        UPLOAD_ROUTE, json=upload_request_body(),
        headers=auth_header(sleepy_token))
    assert response.status_code == 403


def test_upload_unknown_user_403(client, dopey_token, upload_env):
    response = client.post(
        UPLOAD_ROUTE, json=upload_request_body(),
        headers=auth_header(dopey_token))
    assert response.status_code == 403


def test_upload_no_token_401(client, upload_env):
    response = client.post(UPLOAD_ROUTE, json=upload_request_body())
    assert response.status_code == 401


def test_upload_success_returns_pinned_urls(client, grumpy_token, upload_env):
    response = client.post(
        UPLOAD_ROUTE, json=upload_request_body(),
        headers=auth_header(grumpy_token))
    assert response.status_code == 200
    data = response.get_json()
    assert data["uuid"] == UUID
    assert data["uri"] == DATASET_URI

    items = data["upload_urls"]["items"]
    assert len(items) == 1
    (item,) = items.values()
    assert item["relpath"] == "data.txt"
    assert item["headers"]["Content-MD5"] == "pinned-md5-b64"
    assert item["headers"]["x-amz-meta-checksum"] == \
        "9a0364b9e99bb480dd25e1f0284c8555"

    # Proto-dataset was created with the requested name and metadata.
    proto = upload_env["proto"]
    assert proto.created
    assert upload_env["admin_metadata"]["name"] == "my-dataset"
    assert proto.tags == ["science"]
    assert proto.annotations == {"project": "test"}

    # Pending upload row recorded.
    pending = PendingUpload.query.filter_by(uuid=UUID).first()
    assert pending is not None
    assert pending.uri == DATASET_URI
    assert pending.name == "my-dataset"


def test_upload_writes_overlays_to_storage(client, grumpy_token, upload_env):
    body = upload_request_body(overlays={"quality": {"id1": "good"}})
    response = client.post(
        UPLOAD_ROUTE, json=body, headers=auth_header(grumpy_token))
    assert response.status_code == 200
    assert upload_env["proto"]._storage_broker.overlays == {
        "quality": {"id1": "good"}}


def test_upload_rejects_non_md5_hash_function(client, grumpy_token, upload_env):
    body = upload_request_body(hash_function="sha256_hexdigest")
    response = client.post(
        UPLOAD_ROUTE, json=body, headers=auth_header(grumpy_token))
    assert response.status_code == 400


def test_upload_rejects_invalid_dataset_name(client, grumpy_token, upload_env):
    body = upload_request_body(name="INVALID!!!NAME with spaces")
    response = client.post(
        UPLOAD_ROUTE, json=body, headers=auth_header(grumpy_token))
    assert response.status_code == 400


def test_upload_storage_access_denied_502(
        client, grumpy_token, upload_env, monkeypatch):
    def denied_generate_proto_dataset(admin_metadata, base_uri, **kw):
        raise ClientError(
            {"Error": {"Code": "AccessDenied", "Message": "Access Denied"}},
            "PutObject")

    monkeypatch.setattr(
        dtoolcore, "generate_proto_dataset", denied_generate_proto_dataset)
    response = client.post(
        UPLOAD_ROUTE, json=upload_request_body(),
        headers=auth_header(grumpy_token))
    assert response.status_code == 502
    assert b"AccessDenied" in response.data


def test_upload_conflict_when_registered(client, grumpy_token, upload_env):
    upload_env["uri_exists"] = True
    response = client.post(
        UPLOAD_ROUTE, json=upload_request_body(),
        headers=auth_header(grumpy_token))
    assert response.status_code == 409


def test_upload_conflict_same_uuid_different_location(
        client, grumpy_token, upload_env):
    from dservercore import sql_db
    sql_db.session.add(PendingUpload(
        uuid=UUID, uri=f"s3://other-bucket/{UUID}",
        base_uri="s3://other-bucket", name="other", creator_username="x",
        frozen_at=1.0, manifest={"items": {}}))
    sql_db.session.commit()

    response = client.post(
        UPLOAD_ROUTE, json=upload_request_body(),
        headers=auth_header(grumpy_token))
    assert response.status_code == 409


def test_upload_resume_reuses_proto_and_updates_row(
        client, grumpy_token, upload_env):
    # First request creates proto + pending row.
    response = client.post(
        UPLOAD_ROUTE, json=upload_request_body(),
        headers=auth_header(grumpy_token))
    assert response.status_code == 200
    first_proto = upload_env["proto"]

    # Make the existing proto loadable, then retry with a new name.
    upload_env["resumable_proto"] = first_proto
    upload_env["proto"] = None
    response = client.post(
        UPLOAD_ROUTE, json=upload_request_body(name="renamed-dataset"),
        headers=auth_header(grumpy_token))
    assert response.status_code == 200

    # No second proto-dataset was created; the row was refreshed.
    assert upload_env["proto"] is None
    assert PendingUpload.query.filter_by(uuid=UUID).count() == 1
    pending = PendingUpload.query.filter_by(uuid=UUID).first()
    assert pending.name == "renamed-dataset"


def test_upload_keeps_created_at(client, grumpy_token, upload_env):
    """A dataset copied to dserver keeps the time it was created at."""
    response = client.post(
        UPLOAD_ROUTE, json=upload_request_body(created_at=1500000000.5),
        headers=auth_header(grumpy_token))
    assert response.status_code == 200, response.get_data(as_text=True)
    assert upload_env["admin_metadata"]["created_at"] == 1500000000.5


def test_upload_without_created_at_is_created_now(
        client, grumpy_token, upload_env):
    """Clients that do not send created_at get the time of the upload."""
    import time

    before = time.time()
    response = client.post(
        UPLOAD_ROUTE, json=upload_request_body(),
        headers=auth_header(grumpy_token))
    assert response.status_code == 200
    assert before - 1 <= upload_env["admin_metadata"]["created_at"] \
        <= time.time() + 1


CREATOR = {
    "creator_scheme": "orcid",
    "creator_id": "https://orcid.org/0000-0002-1825-0097",
}
UPLOADER = {"scheme": "orcid", "id": "https://orcid.org/0000-0001-2345-6789"}


def creator_keys(admin_metadata):
    return {k: v for k, v in admin_metadata.items()
            if k.startswith("creator_") and k != "creator_username"}


@pytest.fixture
def uploader_identity(monkeypatch):
    """The uploading user logged in with an identity."""
    monkeypatch.setattr(plugin, "current_identity", lambda: dict(UPLOADER))


def test_upload_names_creator_of_request(
        client, grumpy_token, upload_env, uploader_identity):
    """The creator the request names is named before freezing."""
    response = client.post(
        UPLOAD_ROUTE, headers=auth_header(grumpy_token),
        json=upload_request_body(creator=CREATOR))
    assert response.status_code == 200, response.get_data(as_text=True)
    admin_metadata = upload_env["admin_metadata"]
    assert admin_metadata["type"] == "protodataset"
    assert creator_keys(admin_metadata) == CREATOR
    assert admin_metadata["creator_username"] == "grumpy"


def test_upload_names_uploader_as_creator(
        client, grumpy_token, upload_env, uploader_identity):
    """Without a creator in the request, the uploader is named."""
    response = client.post(
        UPLOAD_ROUTE, headers=auth_header(grumpy_token),
        json=upload_request_body())
    assert response.status_code == 200
    assert creator_keys(upload_env["admin_metadata"]) == {
        "creator_scheme": UPLOADER["scheme"],
        "creator_id": UPLOADER["id"],
    }


def test_upload_without_creator(client, grumpy_token, upload_env):
    """No creator in the request and no known identity of the uploader."""
    response = client.post(
        UPLOAD_ROUTE, headers=auth_header(grumpy_token),
        json=upload_request_body())
    assert response.status_code == 200
    assert creator_keys(upload_env["admin_metadata"]) == {}


def test_upload_without_signatures_in_dservercore(
        client, grumpy_token, upload_env, monkeypatch):
    monkeypatch.setattr(plugin, "current_identity", None)
    response = client.post(
        UPLOAD_ROUTE, headers=auth_header(grumpy_token),
        json=upload_request_body())
    assert response.status_code == 200
    assert creator_keys(upload_env["admin_metadata"]) == {}


@pytest.mark.parametrize("creator", [
    {"creator_id": "https://orcid.org/0000-0002-1825-0097"},
    {"creator_scheme": "orcid"},
    dict(CREATOR, creator_id=["not", "a", "string"]),
    dict(CREATOR, creator_scheme=" "),
    # Not the named creator: nothing else gets into the admin metadata.
    {"type": "dataset", "uuid": "hijacked", "frozen_at": 0},
])
def test_upload_ignores_malformed_creator(
        client, grumpy_token, upload_env, creator):
    response = client.post(
        UPLOAD_ROUTE, headers=auth_header(grumpy_token),
        json=upload_request_body(creator=creator))
    assert response.status_code == 200
    admin_metadata = upload_env["admin_metadata"]
    assert admin_metadata["uuid"] == UUID
    assert admin_metadata["type"] == "protodataset"
    assert creator_keys(admin_metadata) == {}


def test_upload_malformed_creator_does_not_name_uploader(
        client, grumpy_token, upload_env, uploader_identity):
    """A request that half names a creator does not mean the uploader."""
    response = client.post(
        UPLOAD_ROUTE, headers=auth_header(grumpy_token),
        json=upload_request_body(creator={"creator_scheme": "orcid"}))
    assert response.status_code == 200
    assert creator_keys(upload_env["admin_metadata"]) == {}


def test_upload_takes_only_creator_keys(client, grumpy_token, upload_env):
    response = client.post(
        UPLOAD_ROUTE, headers=auth_header(grumpy_token),
        json=upload_request_body(creator=dict(
            CREATOR, type="dataset", creator_signature="h.p.s")))
    assert response.status_code == 200
    admin_metadata = upload_env["admin_metadata"]
    assert admin_metadata["type"] == "protodataset"
    assert creator_keys(admin_metadata) == CREATOR


class TestUploadComplete:

    ROUTE = "/signed-urls/upload-complete"

    @pytest.fixture
    def complete_env(self, monkeypatch):
        state = {"registered": [], "proto": FakeProtoDataset(DATASET_URI, UUID)}

        monkeypatch.setattr(
            dtoolcore.ProtoDataSet, "from_uri",
            staticmethod(lambda uri: state["proto"]))
        monkeypatch.setattr(
            dtoolcore.DataSet, "from_uri",
            staticmethod(lambda uri: FakeDataset(uri, UUID)))
        monkeypatch.setattr(
            plugin, "generate_dataset_info",
            lambda dataset, base_uri: {"uri": dataset.uri,
                                       "uuid": dataset.uuid,
                                       "base_uri": base_uri,
                                       "name": dataset.name})
        monkeypatch.setattr(
            plugin, "register_dataset",
            lambda info: state["registered"].append(info))
        return state

    def add_pending(self, uri=DATASET_URI):
        from dservercore import sql_db
        sql_db.session.add(PendingUpload(
            uuid=UUID, uri=uri, base_uri=uri.rsplit("/", 1)[0],
            name="my-dataset", creator_username="grumpy",
            frozen_at=1700000000.0,
            manifest={"items": {}, "hash_function": "md5sum_hexdigest"}))
        sql_db.session.commit()

    def test_requires_register_permission(self, client, sleepy_token,
                                          complete_env):
        self.add_pending()
        response = client.post(
            self.ROUTE, json={"uri": DATASET_URI},
            headers=auth_header(sleepy_token))
        assert response.status_code == 403

    def test_signs_for_uploader_after_registering(
            self, client, grumpy_token, complete_env, monkeypatch):
        """After registering, the core signs for who uploaded, if they may."""
        signed = []
        monkeypatch.setattr(
            plugin, "sign_for_uploader",
            lambda uri: signed.append((uri, len(complete_env["registered"]))))
        self.add_pending()
        response = client.post(
            self.ROUTE, json={"uri": DATASET_URI},
            headers=auth_header(grumpy_token))
        assert response.status_code == 200, response.get_data(as_text=True)
        # Once, and after the dataset has been registered.
        assert signed == [(DATASET_URI, 1)]

    def test_works_with_dservercore_without_signatures(
            self, client, grumpy_token, complete_env, monkeypatch):
        monkeypatch.setattr(plugin, "sign_for_uploader", None)
        self.add_pending()
        response = client.post(
            self.ROUTE, json={"uri": DATASET_URI},
            headers=auth_header(grumpy_token))
        assert response.status_code == 200

    def test_no_pending_400(self, client, grumpy_token, complete_env):
        response = client.post(
            self.ROUTE, json={"uri": DATASET_URI},
            headers=auth_header(grumpy_token))
        assert response.status_code == 400

    def test_uri_mismatch_409(self, client, grumpy_token, complete_env):
        # Pending upload was initiated for a different location.
        self.add_pending(uri=f"s3://other-bucket/{UUID}")
        response = client.post(
            self.ROUTE, json={"uri": DATASET_URI},
            headers=auth_header(grumpy_token))
        assert response.status_code == 409
        # The foreign pending record must not be deleted.
        assert PendingUpload.query.filter_by(uuid=UUID).count() == 1

    def test_freeze_access_denied_502(self, client, grumpy_token,
                                      complete_env):
        def denied_freeze(manifest, frozen_at=None):
            raise ClientError(
                {"Error": {"Code": "AccessDenied",
                           "Message": "Access Denied"}},
                "PutObject")

        complete_env["proto"].freeze_with_manifest = denied_freeze
        self.add_pending()
        response = client.post(
            self.ROUTE, json={"uri": DATASET_URI},
            headers=auth_header(grumpy_token))
        assert response.status_code == 502
        assert b"AccessDenied" in response.data
        # Pending record must survive so the upload can be retried.
        assert PendingUpload.query.filter_by(uuid=UUID).count() == 1

    def test_success_freezes_registers_and_cleans_up(
            self, client, grumpy_token, complete_env):
        self.add_pending()
        response = client.post(
            self.ROUTE, json={"uri": DATASET_URI},
            headers=auth_header(grumpy_token))
        assert response.status_code == 200
        data = response.get_json()
        assert data["status"] == "registered"
        assert data["uuid"] == UUID

        # Frozen with the stored manifest and frozen_at.
        manifest, frozen_at = complete_env["proto"].frozen_with
        assert frozen_at == 1700000000.0
        assert manifest["hash_function"] == "md5sum_hexdigest"

        # Registered in dserver and pending row removed.
        assert len(complete_env["registered"]) == 1
        assert PendingUpload.query.filter_by(uuid=UUID).count() == 0

    def _frozen_meanwhile(self):
        """Fake freeze that fails because another request froze first."""
        def freeze(manifest, frozen_at=None):
            raise dtoolcore.DtoolCoreFrozenDataSetError(
                f"{DATASET_URI} has already been frozen")
        return freeze

    def test_frozen_by_concurrent_request_registers(
            self, client, grumpy_token, complete_env):
        """A concurrent upload-complete may freeze the dataset between this
        request loading the proto dataset and freezing it. That is not an
        error: proceed with registration, as when loading finds a frozen
        dataset."""
        complete_env["proto"].freeze_with_manifest = self._frozen_meanwhile()
        self.add_pending()
        response = client.post(
            self.ROUTE, json={"uri": DATASET_URI},
            headers=auth_header(grumpy_token))
        assert response.status_code == 200
        assert response.get_json()["status"] == "registered"
        assert len(complete_env["registered"]) == 1
        assert PendingUpload.query.filter_by(uuid=UUID).count() == 0

    @pytest.mark.filterwarnings("error::sqlalchemy.exc.SAWarning")
    def test_pending_upload_already_removed_by_concurrent_request(
            self, client, grumpy_token, complete_env):
        """The concurrent request may also have finished, removing the
        pending upload record, before this request cleans it up. That must
        not trip over the missing row ("expected to delete 1 row(s); 0 were
        matched")."""
        from dservercore import sql_db

        frozen_meanwhile = self._frozen_meanwhile()

        def freeze(manifest, frozen_at=None):
            # The other request completes: its own session deletes the row.
            with sql_db.engine.begin() as connection:
                connection.execute(
                    PendingUpload.__table__.delete().where(
                        PendingUpload.__table__.c.uuid == UUID))
            frozen_meanwhile(manifest, frozen_at)

        complete_env["proto"].freeze_with_manifest = freeze
        self.add_pending()
        response = client.post(
            self.ROUTE, json={"uri": DATASET_URI},
            headers=auth_header(grumpy_token))
        assert response.status_code == 200
        assert PendingUpload.query.filter_by(uuid=UUID).count() == 0


class RecordingStorage:
    """Fake storage that records writes of the administrative metadata."""

    def __init__(self):
        self.admin_metadata = None
        self.events = []

    def put_admin_metadata(self, admin_metadata):
        self.admin_metadata = dict(admin_metadata)
        self.events.append("put_admin_metadata")

    def proto_dataset(self, uri):
        storage = self
        proto = FakeProtoDataset(uri, UUID)

        def create():
            storage.put_admin_metadata(storage.admin_metadata)

        def freeze_with_manifest(manifest, frozen_at=None):
            storage.put_admin_metadata(dict(
                storage.admin_metadata, type="dataset", frozen_at=frozen_at))
            storage.events.append("freeze")

        proto.create = create
        proto.freeze_with_manifest = freeze_with_manifest
        return proto

    def dataset(self, uri):
        dataset = FakeDataset(uri, UUID)
        dataset.admin_metadata = self.admin_metadata
        dataset._storage_broker.put_admin_metadata = self.put_admin_metadata
        return dataset


@pytest.mark.parametrize("requested, named", [
    (CREATOR, CREATOR),
    ({}, {"creator_scheme": UPLOADER["scheme"],
          "creator_id": UPLOADER["id"]}),
])
def test_creator_is_frozen_with_dataset_and_not_rewritten(
        client, grumpy_token, upload_env, uploader_identity, monkeypatch,
        requested, named):
    """The creator is named in the proto dataset and frozen with it; the
    administrative metadata is not written again once frozen, also not
    when the server signs for the uploader."""
    storage = RecordingStorage()

    def generate_proto_dataset(admin_metadata, base_uri, **kw):
        storage.admin_metadata = dict(admin_metadata)
        return storage.proto_dataset(f"{base_uri}/{admin_metadata['uuid']}")

    monkeypatch.setattr(
        dtoolcore, "generate_proto_dataset", generate_proto_dataset)
    response = client.post(
        UPLOAD_ROUTE, headers=auth_header(grumpy_token),
        json=upload_request_body(creator=requested))
    assert response.status_code == 200, response.get_data(as_text=True)
    assert storage.events == ["put_admin_metadata"]

    registered = []
    monkeypatch.setattr(
        dtoolcore.ProtoDataSet, "from_uri",
        staticmethod(storage.proto_dataset))
    monkeypatch.setattr(
        dtoolcore.DataSet, "from_uri", staticmethod(storage.dataset))
    monkeypatch.setattr(
        plugin, "generate_dataset_info",
        lambda dataset, base_uri: dict(dataset.admin_metadata,
                                       uri=dataset.uri, base_uri=base_uri))
    monkeypatch.setattr(plugin, "register_dataset", registered.append)
    monkeypatch.setattr(
        plugin, "sign_for_uploader",
        lambda uri: storage.events.append("sign_for_uploader"))
    response = client.post(
        "/signed-urls/upload-complete", json={"uri": DATASET_URI},
        headers=auth_header(grumpy_token))
    assert response.status_code == 200, response.get_data(as_text=True)

    # Frozen with the creator named ...
    assert storage.admin_metadata["type"] == "dataset"
    assert creator_keys(storage.admin_metadata) == named
    assert creator_keys(registered[0]) == named
    # ... and the freeze was the last write of the administrative metadata.
    assert storage.events == [
        "put_admin_metadata", "put_admin_metadata", "freeze",
        "sign_for_uploader"]
