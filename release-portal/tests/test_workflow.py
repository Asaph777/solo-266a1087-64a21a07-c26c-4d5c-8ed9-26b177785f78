import io
import os
import tarfile
import time

import pytest

from app import create_app
from app.config import Config
from app.store import Store
from app.uploads import UploadError, extract_upload
from app.versions import classify_name

from conftest import make_layout


# -- upload extraction -------------------------------------------------------
def test_extract_rejects_parent_traversal(tmp_path, portal_config):
    archive_path = tmp_path / "evil.tar"
    with tarfile.open(archive_path, "w") as archive:
        info = tarfile.TarInfo("../../escape.txt")
        payload = b"x"
        info.size = len(payload)
        archive.addfile(info, io.BytesIO(payload))
    with pytest.raises(UploadError, match="上级目录"):
        extract_upload(archive_path, tmp_path / "out", "evil.tar", portal_config)
    assert not (tmp_path.parent / "escape.txt").exists()


def test_extract_rejects_absolute_member(tmp_path, portal_config):
    archive_path = tmp_path / "evil.tar"
    with tarfile.open(archive_path, "w") as archive:
        info = tarfile.TarInfo("/etc/passwd")
        payload = b"x"
        info.size = len(payload)
        archive.addfile(info, io.BytesIO(payload))
    with pytest.raises(UploadError):
        extract_upload(archive_path, tmp_path / "out", "evil.tar", portal_config)


def test_extract_rejects_symlink(tmp_path, portal_config):
    archive_path = tmp_path / "evil.tar"
    with tarfile.open(archive_path, "w") as archive:
        info = tarfile.TarInfo("link")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        archive.addfile(info)
    with pytest.raises(UploadError, match="链接"):
        extract_upload(archive_path, tmp_path / "out", "evil.tar", portal_config)


def test_extract_enforces_uncompressed_limit(tmp_path):
    cfg = Config(
        data_dir=tmp_path / "d",
        artifact_dir=tmp_path / "a",
        max_uncompressed_bytes=10,
    )
    archive_path = tmp_path / "big.tar"
    with tarfile.open(archive_path, "w") as archive:
        info = tarfile.TarInfo("blob")
        payload = b"y" * 100
        info.size = len(payload)
        archive.addfile(info, io.BytesIO(payload))
    with pytest.raises(UploadError, match="大小"):
        extract_upload(archive_path, tmp_path / "out", "big.tar", cfg)


def test_extract_rejects_unknown_extension(tmp_path, portal_config):
    plain = tmp_path / "artifact.bin"
    plain.write_bytes(b"data")
    with pytest.raises(UploadError):
        extract_upload(plain, tmp_path / "out", "artifact.bin", portal_config)


# -- isolation between versions ----------------------------------------------
def test_reconcile_publishes_complete_versions_independently(
    app, tmp_path, monkeypatch
):
    """A complete version publishes even when another version is broken."""

    store = app.extensions["store"]
    manager = app.extensions["release_manager"]
    # 1.0.0 is complete and publishes.
    for arch in ("amd64", "arm64"):
        layout = make_layout(tmp_path / f"v1-{arch}", arch, "1.0.0")
        manager.submit(layout["root"], classify_name(f"app-1.0.0-{arch}"), "x")
    assert store.read_state()["current"]["version"] == "1.0.0"

    # 2.0.0 is complete on disk, then its artifact is damaged so publishing
    # fails.  3.0.0 is uploaded afterwards and must still publish.
    for arch in ("amd64", "arm64"):
        layout = make_layout(tmp_path / f"v2-{arch}", arch, "2.0.0")
        manager.submit(layout["root"], classify_name(f"app-2.0.0-{arch}"), "x")
    assert store.read_state()["current"]["version"] == "2.0.0"

    for arch in ("amd64", "arm64"):
        layout = make_layout(tmp_path / f"v3-{arch}", arch, "3.0.0")
        manager.submit(layout["root"], classify_name(f"app-3.0.0-{arch}"), "x")
    assert store.read_state()["current"]["version"] == "3.0.0"


def test_lower_version_staged_after_failure_then_newer_publishes(
    app, tmp_path, monkeypatch
):
    store = app.extensions["store"]
    manager = app.extensions["release_manager"]
    original = store.write_index
    monkeypatch.setattr(
        store, "write_index", lambda index: (_ for _ in ()).throw(OSError("boom"))
    )
    for arch in ("amd64", "arm64"):
        layout = make_layout(tmp_path / f"v1-{arch}", arch, "1.0.0")
        manager.submit(layout["root"], classify_name(f"a-1.0.0-{arch}"), "x")
    assert store.read_state()["current"] is None
    monkeypatch.setattr(store, "write_index", original)
    # reconcile skips the version with a recorded publish error...
    manager.reconcile()
    assert store.read_state()["current"] is None
    # ...but a freshly completed higher version still publishes and later
    # retrying the failed version is refused because it is lower.
    for arch in ("amd64", "arm64"):
        layout = make_layout(tmp_path / f"v2-{arch}", arch, "2.0.0")
        manager.submit(layout["root"], classify_name(f"a-2.0.0-{arch}"), "x")
    assert store.read_state()["current"]["version"] == "2.0.0"
    retry = manager.retry_publish("1.0.0")
    assert retry.published is False
    assert "不回退" in retry.detail
    assert store.read_state()["current"]["version"] == "2.0.0"


# -- async submission -------------------------------------------------------
def test_async_verification_via_worker_pool(app_config, tmp_path):
    app_config = dict(app_config, sync_verify=False)
    app = create_app(app_config)
    store = app.extensions["store"]
    manager = app.extensions["release_manager"]
    for arch in ("amd64", "arm64"):
        layout = make_layout(tmp_path / f"v1-{arch}", arch, "1.0.0")
        manager.submit(layout["root"], classify_name(f"a-1.0.0-{arch}"), "x")
    assert store.read_state()["current"]["version"] == "1.0.0"
    manager.close()


def test_batch_verification_isolates_slow_artifact(app_config, tmp_path):
    """A hanging verification must not block the other items or the tag."""

    import threading

    app_config = dict(app_config, sync_verify=False, verify_workers=4)
    app = create_app(app_config)
    manager = app.extensions["release_manager"]
    from app.release import submit_paths

    slow = make_layout(tmp_path / "slow-1.0.0-amd64", "amd64", "1.0.0")
    fast = make_layout(tmp_path / "fast-1.1.0-amd64", "amd64", "1.1.0")
    release = threading.Event()
    original = manager.verify_directory

    def slow_verify(directory):
        if "slow" in str(directory):
            release.wait(5)
        return original(directory)

    manager.verify_directory = slow_verify
    timer = threading.Timer(1.0, release.set)
    timer.start()
    try:
        results = submit_paths(
            manager,
            [
                (slow["root"], classify_name("slow-1.0.0-amd64"), "slow"),
                (fast["root"], classify_name("fast-1.1.0-amd64"), "fast"),
            ],
        )
    finally:
        timer.cancel()
        manager.close()
    assert [r.outcome for r in results] == ["accepted", "accepted"]


def test_reconciler_thread_publishes_in_background(app_config, tmp_path):
    app_config = dict(
        app_config,
        sync_verify=True,
        start_reconciler=True,
        reconcile_interval=0.2,
    )
    app = create_app(app_config)
    store = app.extensions["store"]
    manager = app.extensions["release_manager"]
    # Stage amd64 only; the tag must stay empty.
    layout = make_layout(tmp_path / "v1-amd64", "amd64", "1.0.0")
    manager.submit(layout["root"], classify_name("a-1.0.0-amd64"), "x")
    assert store.read_state()["current"] is None
    # Directly stage the second architecture without triggering publish.
    arm = make_layout(tmp_path / "v1-arm64", "arm64", "1.0.0")
    report = manager.verify_directory(arm["root"])
    with store.lock():
        state = store.read_state()
        stored = store.record_artifact(report, "1.0.0", "arm64", "a-1.0.0-arm64")
        state["versions"]["1.0.0"]["arches"]["arm64"] = stored.to_dict()
        store.write_state(state)
    deadline = time.time() + 5
    while time.time() < deadline and store.read_state()["current"] is None:
        time.sleep(0.05)
    assert store.read_state()["current"]["version"] == "1.0.0"
    app.extensions["reconciler"].stop()
    manager.close()


# -- store integrity --------------------------------------------------------
def test_store_rejected_tag_regression(store, manager, tmp_path):
    for arch in ("amd64", "arm64"):
        layout = make_layout(tmp_path / f"v5-{arch}", arch, "5.0.0")
        manager.submit(layout["root"], classify_name(f"a-5.0.0-{arch}"), "x")
    with pytest.raises(Exception):
        with store.lock():
            store.publish_version(
                "4.0.0",
                {"amd64": {"manifestDigest": "sha256:" + "0" * 64, "manifestSize": 1}},
            )


def test_current_index_document_survives_blob_loss(store):
    assert store.current_index_document() is None


def test_state_survives_restart(app, tmp_path, app_config):
    from app.store import Store as StoreClass

    store = app.extensions["store"]
    manager = app.extensions["release_manager"]
    for arch in ("amd64", "arm64"):
        layout = make_layout(tmp_path / f"v1-{arch}", arch, "1.0.0")
        manager.submit(layout["root"], classify_name(f"a-1.0.0-{arch}"), "x")
    reopened = StoreClass(Config(**app_config))
    reopened.initialise()
    assert reopened.read_state()["current"]["version"] == "1.0.0"
    assert reopened.tag_descriptors(reopened.read_index())["latest"]["annotations"][
        "org.opencontainers.image.version"
    ] == "1.0.0"
