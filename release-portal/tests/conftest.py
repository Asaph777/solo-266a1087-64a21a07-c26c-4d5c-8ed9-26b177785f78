"""Shared pytest fixtures and OCI layout builders for the test suite."""

from __future__ import annotations

import hashlib
import json
import sys
import tarfile
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import create_app  # noqa: E402
from app.config import Config  # noqa: E402

INDEX_MT = "application/vnd.oci.image.index.v1+json"
MANIFEST_MT = "application/vnd.oci.image.manifest.v1+json"
CONFIG_MT = "application/vnd.oci.image.config.v1+json"
LAYER_MT = "application/vnd.oci.image.layer.v1.tar+gzip"


def digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def canonical(document: Any) -> bytes:
    return json.dumps(
        document, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()


def write_blob(root: Path, data: bytes) -> str:
    value = digest(data)
    target = root / "blobs" / "sha256" / value.split(":", 1)[1]
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return value


def blob_path(root: Path, value: str) -> Path:
    return root / "blobs" / "sha256" / value.split(":", 1)[1]


def make_layout(
    root: Path,
    arch: str = "amd64",
    version: str = "1.0.0",
    *,
    os_name: str = "linux",
    layers: int = 2,
    config_arch: str | None = None,
    extra_manifest_platform: str | None = None,
    ref_name: str | None = None,
) -> dict[str, Any]:
    """Create a single-architecture OCI layout and return descriptors."""

    root.mkdir(parents=True, exist_ok=True)
    (root / "oci-layout").write_text(
        json.dumps({"imageLayoutVersion": "1.0.0"}), encoding="utf-8"
    )
    layer_descriptors = []
    for position in range(layers):
        payload = f"layer {position} of {arch} {version} build {os_name}".encode()
        layer_descriptors.append(
            {
                "mediaType": LAYER_MT,
                "digest": write_blob(root, payload),
                "size": len(payload),
            }
        )
    config = {
        "architecture": config_arch or arch,
        "os": os_name,
        "created": "2026-01-01T00:00:00Z",
        "config": {},
        "rootfs": {"type": "layers", "diff_ids": [d["digest"] for d in layer_descriptors]},
        "history": [],
    }
    config_bytes = canonical(config)
    config_digest = write_blob(root, config_bytes)
    manifest = {
        "schemaVersion": 2,
        "mediaType": MANIFEST_MT,
        "config": {"mediaType": CONFIG_MT, "digest": config_digest, "size": len(config_bytes)},
        "layers": layer_descriptors,
    }
    manifest_bytes = canonical(manifest)
    manifest_digest = write_blob(root, manifest_bytes)
    descriptor = {
        "mediaType": MANIFEST_MT,
        "digest": manifest_digest,
        "size": len(manifest_bytes),
        "platform": {"architecture": extra_manifest_platform or arch, "os": os_name},
    }
    index = {
        "schemaVersion": 2,
        "mediaType": INDEX_MT,
        "manifests": [descriptor],
        "annotations": {
            "org.opencontainers.image.version": version,
            "org.opencontainers.image.ref.name": ref_name or version,
        },
    }
    index_bytes = canonical(index)
    (root / "index.json").write_bytes(index_bytes)
    return {
        "root": root,
        "manifest": manifest_digest,
        "manifest_size": len(manifest_bytes),
        "config": config_digest,
        "layers": [d["digest"] for d in layer_descriptors],
        "index": digest(index_bytes),
        "descriptor": descriptor,
    }


def tar_directory(source: Path, target: Path, arc_root: str | None = None) -> Path:
    with tarfile.open(target, "w") as archive:
        for path in sorted(source.rglob("*")):
            archive.add(
                path,
                arcname=str(Path(arc_root or source.name) / path.relative_to(source)),
            )
    return target


@pytest.fixture()
def app_config(tmp_path: Path) -> dict[str, Any]:
    data = tmp_path / "data"
    artifacts = tmp_path / "artifacts"
    data.mkdir()
    artifacts.mkdir()
    return {
        "data_dir": data,
        "artifact_dir": artifacts,
        "tag": "latest",
        "arches": ("amd64", "arm64"),
        "verify_workers": 2,
        "reconcile_interval": 60,
        "start_reconciler": False,
        "sync_verify": True,
        "secret_key": "test",
    }


@pytest.fixture()
def portal_config(app_config: dict[str, Any]) -> Config:
    return Config(**app_config)


@pytest.fixture()
def app(app_config: dict[str, Any]):
    application = create_app(app_config)
    application.config.update(TESTING=True)
    yield application


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def store(app):
    return app.extensions["store"]


@pytest.fixture()
def manager(app):
    return app.extensions["release_manager"]


@pytest.fixture()
def artifacts_dir(app_config: dict[str, Any]) -> Path:
    return app_config["artifact_dir"]


@pytest.fixture()
def data_dir(app_config: dict[str, Any]) -> Path:
    return app_config["data_dir"]
