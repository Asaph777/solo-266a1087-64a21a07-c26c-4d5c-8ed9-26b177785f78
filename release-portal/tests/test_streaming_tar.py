"""Ingesting uncompressed OCI tars in place: chunked reads, retention, cleanup."""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
from pathlib import Path

import pytest

from app.layout import (
    LayoutError,
    TarSource,
    is_uncompressed_tar,
    normalize_member_name,
    source_for_path,
)
from app.oci import blob_file, verify_source
from app.release import OUTCOME_ACCEPTED
from app.store import StoreError
from app.versions import classify_name

from conftest import blob_path, make_layout, write_blob


def sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def build_tar(layout_root: Path, target: Path, arc_root: str | None = None) -> Path:
    """Build a tar with exactly one entry per file or directory."""

    target.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(target, "w") as archive:
        for path in sorted(layout_root.rglob("*")):
            archive.add(
                path,
                arcname=str(
                    Path(arc_root or layout_root.name) / path.relative_to(layout_root)
                ),
                recursive=False,
            )
    return target


# -- TarSource unit behaviour -------------------------------------------------
def test_tar_source_reads_members_in_chunks(tmp_path):
    layout = make_layout(tmp_path / "app-1.0.0-amd64", "amd64", "1.0.0", layers=3)
    archive = build_tar(layout["root"], tmp_path / "app-1.0.0-amd64.tar")
    source = TarSource(archive)
    assert source.error is None
    assert source.is_file("index.json")
    assert source.is_file("oci-layout")
    layer = layout["layers"][0]
    relative = f"blobs/{layer.split(':', 1)[0]}/{layer.split(':', 1)[1]}"
    assert source.file_size(relative) is not None
    # Small chunks still reassemble to the exact bytes and digest.
    data = b"".join(source.iter_chunks(relative, chunk_size=7))
    assert hashlib.sha256(data).hexdigest() == layer.split(":", 1)[1]


def test_tar_source_detects_single_top_level_directory(tmp_path):
    layout = make_layout(tmp_path / "src" / "app-1.0.0-arm64", "arm64", "1.0.0")
    archive = build_tar(layout["root"], tmp_path / "bundle.tar", arc_root="bundle")
    source = TarSource(archive)
    assert source.error is None
    assert source.is_file("index.json")
    report = verify_source(source, 10**9, 10**6)
    assert report.ok, report.errors
    assert report.arch == "arm64"


def test_tar_source_rejects_two_nested_layouts(tmp_path):
    first = make_layout(tmp_path / "one" / "app-1.0.0-amd64", "amd64", "1.0.0")
    second = make_layout(tmp_path / "two" / "app-1.0.0-arm64", "arm64", "1.0.0")
    archive = tmp_path / "both.tar"
    with tarfile.open(archive, "w") as handle:
        for root, name in ((first["root"], "one"), (second["root"], "two")):
            for path in sorted(root.rglob("*")):
                handle.add(
                    path,
                    arcname=str(Path(name) / path.relative_to(root)),
                    recursive=False,
                )
    source = TarSource(archive)
    assert source.error and "多个 OCI 布局" in source.error


def test_tar_source_zip_is_rejected_by_source_for_path(tmp_path):
    layout = make_layout(tmp_path / "src" / "app-1.0.0-amd64", "amd64", "1.0.0")
    compressed = tmp_path / "app-1.0.0-amd64.tar.gz"
    with tarfile.open(compressed, "w:gz") as handle:
        handle.add(layout["root"], arcname="app-1.0.0-amd64")
    with pytest.raises(LayoutError, match="未压缩"):
        source_for_path(compressed)


def test_tar_source_rejects_unsafe_member(tmp_path):
    archive = tmp_path / "evil.tar"
    with tarfile.open(archive, "w") as handle:
        info = tarfile.TarInfo("../escape")
        payload = b"x"
        info.size = len(payload)
        handle.addfile(info, io.BytesIO(payload))
    with pytest.raises(LayoutError, match="上级目录"):
        normalize_member_name("../escape")
    source = TarSource(archive)
    assert source.error and "上级目录" in source.error


def test_tar_source_rejects_symlink(tmp_path):
    archive = tmp_path / "link.tar"
    with tarfile.open(archive, "w") as handle:
        info = tarfile.TarInfo("link")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        handle.addfile(info)
    source = TarSource(archive)
    assert source.error and "链接" in source.error


def test_tar_source_reports_truncation(tmp_path):
    layout = make_layout(tmp_path / "app-1.0.0-amd64", "amd64", "1.0.0")
    archive = build_tar(layout["root"], tmp_path / "app-1.0.0-amd64.tar")
    raw = archive.read_bytes()
    archive.write_bytes(raw[: len(raw) // 2])
    source = TarSource(archive)
    assert source.error is not None


@pytest.mark.parametrize("name,expected", [
    ("app-1.0.0-amd64.tar", True),
    ("app-1.0.0-amd64.oci", True),
    ("app-1.0.0-amd64.tar.gz", False),
    ("app-1.0.0-amd64.zip", False),
])
def test_is_uncompressed_tar(name, expected):
    assert is_uncompressed_tar(name) is expected


def test_large_layer_is_hashed_in_bounded_memory(tmp_path, monkeypatch):
    """A big layer must not be buffered whole in memory."""

    layout = make_layout(tmp_path / "app-1.0.0-amd64", "amd64", "1.0.0", layers=1)
    payload = b"A" * (8 * 1024 * 1024)
    # Rewrite the layer (and everything that references it) with a large blob.
    new_digest = write_blob(layout["root"], payload)
    manifest_bytes = blob_path(layout["root"], layout["manifest"]).read_bytes()
    manifest = json.loads(manifest_bytes)
    manifest["layers"][0]["digest"] = new_digest
    manifest["layers"][0]["size"] = len(payload)

    rewritten = json.dumps(
        manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()
    new_manifest = write_blob(layout["root"], rewritten)
    index_path = layout["root"] / "index.json"
    index = json.loads(index_path.read_bytes())
    index["manifests"][0]["digest"] = new_manifest
    index["manifests"][0]["size"] = len(rewritten)
    index_path.write_bytes(
        json.dumps(
            index, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
    )
    archive = build_tar(layout["root"], tmp_path / "app-1.0.0-amd64.tar")

    source = TarSource(archive)
    assert source.error is None
    relative = f"blobs/sha256/{new_digest.split(':', 1)[1]}"

    seen_sizes: list[int] = []
    original = source.iter_chunks

    def counting(name, chunk_size=1024 * 1024):
        for chunk in original(name, chunk_size):
            seen_sizes.append(len(chunk))
            yield chunk

    monkeypatch.setattr(source, "iter_chunks", counting)
    digest_hex, total = source.hash(relative, "sha256", len(payload) + 1)
    assert digest_hex == new_digest.split(":", 1)[1]
    assert total == len(payload)
    # Reads are chunked rather than materialising the layer in one piece.
    assert len(seen_sizes) >= len(payload) // (1024 * 1024)
    assert max(seen_sizes) <= 1024 * 1024


def test_large_layer_verifies(tmp_path):
    layout = make_layout(tmp_path / "app-1.0.0-amd64", "amd64", "1.0.0", layers=1)
    payload = b"B" * (4 * 1024 * 1024)
    new_digest = write_blob(layout["root"], payload)
    manifest = json.loads(blob_path(layout["root"], layout["manifest"]).read_bytes())
    manifest["layers"][0]["digest"] = new_digest
    manifest["layers"][0]["size"] = len(payload)
    rewritten = json.dumps(
        manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()
    new_manifest = write_blob(layout["root"], rewritten)
    index_path = layout["root"] / "index.json"
    index = json.loads(index_path.read_bytes())
    index["manifests"][0]["digest"] = new_manifest
    index["manifests"][0]["size"] = len(rewritten)
    index_path.write_bytes(
        json.dumps(
            index, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
    )
    archive = build_tar(layout["root"], tmp_path / "app-1.0.0-amd64.tar")
    report = verify_source(TarSource(archive), 10**9, 10**6)
    assert report.ok, report.errors


# -- end-to-end ingest --------------------------------------------------------
def submit_tar(manager, archive: Path, arch: str, version: str):
    name = archive.name
    classification = classify_name(name)
    assert classification.version is not None and classification.arch == arch
    return manager.submit(archive, classification, name)


def test_uncompressed_tar_ingested_without_extract_copy(
    app, manager, tmp_path, artifacts_dir
):
    store = app.extensions["store"]
    layout = make_layout(tmp_path / "src" / "app-9.0.0-amd64", "amd64", "9.0.0")
    archive = build_tar(
        layout["root"], artifacts_dir / "app-9.0.0-amd64.tar"
    )
    archive_digest = sha256_file(archive)
    client = app.test_client()
    response = client.post(
        "/submit",
        data={"local_path": [str(archive)]},
        follow_redirects=True,
    )
    assert response.status_code == 200
    state = store.read_state()
    assert "amd64" in state["versions"]["9.0.0"]["arches"]
    # No scratch extraction was created for a direct tar read.
    assert not any(store.work_dir.iterdir())
    # The retained artifact satisfies verification and matches descriptor
    # bytes (size + SHA-256).
    retained = store.artifact_source("9.0.0", "amd64")
    assert retained is not None
    report = store.verify_artifact_dir(retained)
    assert report.ok, report.errors
    for obj in report.objects:
        path = blob_file(retained, obj.digest)
        assert path.stat().st_size == obj.expected_size
        assert sha256_file(path) == obj.digest.split(":", 1)[1]
    # The operator's original tar was never modified.
    assert sha256_file(archive) == archive_digest


def test_ingest_survives_removing_source_tar_and_publishes(
    app, manager, tmp_path, artifacts_dir
):
    store = app.extensions["store"]
    amd_dir = make_layout(tmp_path / "src-amd", "amd64", "4.0.0")
    arm_dir = make_layout(tmp_path / "src-arm", "arm64", "4.0.0")
    amd = build_tar(amd_dir["root"], artifacts_dir / "app-4.0.0-amd64.tar")
    arm = build_tar(arm_dir["root"], artifacts_dir / "app-4.0.0-arm64.tar")

    first = submit_tar(manager, amd, "amd64", "4.0.0")
    assert first.outcome == OUTCOME_ACCEPTED and not first.published
    # Remove the source tar after a successful ingest.
    amd.unlink()
    assert not amd.exists()

    second = submit_tar(manager, arm, "arm64", "4.0.0")
    assert second.outcome == OUTCOME_ACCEPTED
    assert second.published is True
    assert store.read_state()["current"]["version"] == "4.0.0"
    # Now remove the second tar too; the retained artifacts still republish.
    arm.unlink()
    retry = manager.retry_publish("4.0.0")
    assert retry.published is True
    assert store.read_state()["current"]["version"] == "4.0.0"


def test_uploaded_uncompressed_tar_is_read_in_place(app, store, tmp_path):
    layout = make_layout(tmp_path / "src" / "app-3.4.5-amd64", "amd64", "3.4.5")
    archive = build_tar(layout["root"], tmp_path / "app-3.4.5-amd64.tar")
    client = app.test_client()
    with archive.open("rb") as handle:
        response = client.post(
            "/submit",
            data={"artifact": (io.BytesIO(handle.read()), archive.name)},
            content_type="multipart/form-data",
            follow_redirects=True,
        )
    assert response.status_code == 200
    state = store.read_state()
    assert "amd64" in state["versions"]["3.4.5"]["arches"]
    assert not any(store.work_dir.iterdir())


# -- failure paths ------------------------------------------------------------
def test_truncated_tar_is_rejected_with_reason_and_cleanup(
    app, store, tmp_path, artifacts_dir
):
    layout = make_layout(tmp_path / "src" / "app-2.2.2-amd64", "amd64", "2.2.2")
    archive = build_tar(layout["root"], artifacts_dir / "app-2.2.2-amd64.tar")
    raw = archive.read_bytes()
    # Cut inside the last member's data, before the end-of-archive marker.
    last_end = 0
    with tarfile.open(archive, "r:") as handle:
        for member in handle:
            last_end = max(last_end, member.offset_data + member.size)
    archive.write_bytes(raw[: last_end - 100])

    client = app.test_client()
    response = client.post(
        "/submit", data={"local_path": [str(archive)]}, follow_redirects=True
    )
    body = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "核验未通过" in body
    assert "截断" in body or "归档" in body
    state = store.read_state()
    assert "2.2.2" not in state["versions"]
    assert not store.artifact_dir_for("2.2.2", "amd64").exists()
    assert not any(store.work_dir.iterdir())
    attempts = store.attempts_for("2.2.2")
    assert attempts and attempts[-1]["outcome"] == "rejected"


def test_corrupt_layer_inside_tar_is_rejected(app, store, tmp_path, artifacts_dir):
    layout = make_layout(tmp_path / "src" / "app-6.1.0-amd64", "amd64", "6.1.0")
    data = bytearray(blob_path(layout["root"], layout["layers"][0]).read_bytes())
    data[-1] ^= 0xFF
    blob_path(layout["root"], layout["layers"][0]).write_bytes(bytes(data))
    archive = build_tar(layout["root"], artifacts_dir / "app-6.1.0-amd64.tar")

    client = app.test_client()
    response = client.post(
        "/submit", data={"local_path": [str(archive)]}, follow_redirects=True
    )
    body = response.get_data(as_text=True)
    assert "核验未通过" in body
    assert "6.1.0" not in store.read_state()["versions"]
    assert not store.artifact_dir_for("6.1.0", "amd64").exists()


def test_write_failure_cleans_staging_and_reports(
    app, store, tmp_path, artifacts_dir, monkeypatch
):
    layout = make_layout(tmp_path / "src" / "app-8.8.0-amd64", "amd64", "8.8.0")
    archive = build_tar(layout["root"], artifacts_dir / "app-8.8.0-amd64.tar")

    def boom(*args, **kwargs):
        raise StoreError("磁盘写入失败")

    monkeypatch.setattr(store, "_stream_to_file", boom)
    client = app.test_client()
    response = client.post(
        "/submit", data={"local_path": [str(archive)]}, follow_redirects=True
    )
    body = response.get_data(as_text=True)
    assert "写入对象库失败" in body
    assert "8.8.0" not in store.read_state()["versions"]
    assert not store.artifact_dir_for("8.8.0", "amd64").exists()
    # No half-written staging directory survives.
    assert not [p for p in store.articles_dir.iterdir() if p.name.startswith(".tmp-")]


def test_digest_mismatch_during_retention_discards_file(store, tmp_path):
    """A byte change between verify and retention must not be kept."""

    from app.layout import DirectorySource

    layout = make_layout(tmp_path / "src" / "app-1.0.0-amd64", "amd64", "1.0.0")
    report = store.verify_artifact_dir(layout["root"])
    assert report.ok
    source = DirectorySource(layout["root"])
    # Flip a byte after verification but before retention.
    target = blob_path(layout["root"], layout["layers"][0])
    data = bytearray(target.read_bytes())
    data[0] ^= 0xFF
    target.write_bytes(bytes(data))

    with pytest.raises(StoreError):
        store.record_artifact(report, "1.0.0", "amd64", "tampered", source=source)
    assert not store.artifact_dir_for("1.0.0", "amd64").exists()
    assert not blob_file(store.root, layout["layers"][0]).exists()
    assert not [p for p in store.articles_dir.iterdir() if p.name.startswith(".tmp-")]
