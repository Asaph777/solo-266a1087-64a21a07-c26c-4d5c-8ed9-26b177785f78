"""Generate throwaway single-architecture OCI layouts for demos and tests."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

INDEX_MEDIA_TYPE = "application/vnd.oci.image.index.v1+json"
MANIFEST_MEDIA_TYPE = "application/vnd.oci.image.manifest.v1+json"
CONFIG_MEDIA_TYPE = "application/vnd.oci.image.config.v1+json"
LAYER_MEDIA_TYPE = "application/vnd.oci.image.layer.v1.tar+gzip"


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _canonical(document: Any) -> bytes:
    return json.dumps(
        document, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()


def build_layout(
    target: Path,
    arch: str,
    version: str,
    *,
    os_name: str = "linux",
    layer_payloads: list[bytes] | None = None,
    extra_annotations: dict[str, str] | None = None,
    multi_arch: bool = False,
) -> dict[str, str]:
    """Write an OCI layout for one image and return key digests."""

    blobs = target / "blobs" / "sha256"
    blobs.mkdir(parents=True, exist_ok=True)
    (target / "oci-layout").write_text(
        json.dumps({"imageLayoutVersion": "1.0.0"}), encoding="utf-8"
    )

    payloads = layer_payloads or [f"layer for {arch} {version}".encode()]
    layer_descriptors = []
    for payload in payloads:
        digest = _digest(payload)
        (blobs / digest.split(":", 1)[1]).write_bytes(payload)
        layer_descriptors.append(
            {
                "mediaType": LAYER_MEDIA_TYPE,
                "digest": digest,
                "size": len(payload),
                "annotations": {"org.opencontainers.image.title": "layer.tar.gz"},
            }
        )

    config = {
        "architecture": arch,
        "os": os_name,
        "created": "2026-01-01T00:00:00Z",
        "config": {},
        "rootfs": {
            "type": "layers",
            "diff_ids": [
                "sha256:" + hashlib.sha256(payload).hexdigest() for payload in payloads
            ],
        },
        "history": [],
    }
    config_bytes = _canonical(config)
    config_digest = _digest(config_bytes)
    (blobs / config_digest.split(":", 1)[1]).write_bytes(config_bytes)

    manifest = {
        "schemaVersion": 2,
        "mediaType": MANIFEST_MEDIA_TYPE,
        "config": {
            "mediaType": CONFIG_MEDIA_TYPE,
            "digest": config_digest,
            "size": len(config_bytes),
        },
        "layers": layer_descriptors,
    }
    manifest_bytes = _canonical(manifest)
    manifest_digest = _digest(manifest_bytes)
    (blobs / manifest_digest.split(":", 1)[1]).write_bytes(manifest_bytes)

    manifest_descriptor = {
        "mediaType": MANIFEST_MEDIA_TYPE,
        "digest": manifest_digest,
        "size": len(manifest_bytes),
        "platform": {"architecture": arch, "os": os_name},
    }
    annotations = {
        "org.opencontainers.image.version": version,
        "org.opencontainers.image.ref.name": version,
    }
    annotations.update(extra_annotations or {})
    manifests = [manifest_descriptor]
    if multi_arch:
        other_arch = "arm64" if arch == "amd64" else "amd64"
        other_config = dict(config, architecture=other_arch)
        other_config_bytes = _canonical(other_config)
        other_config_digest = _digest(other_config_bytes)
        (blobs / other_config_digest.split(":", 1)[1]).write_bytes(other_config_bytes)
        other_manifest = {
            "schemaVersion": 2,
            "mediaType": MANIFEST_MEDIA_TYPE,
            "config": {
                "mediaType": CONFIG_MEDIA_TYPE,
                "digest": other_config_digest,
                "size": len(other_config_bytes),
            },
            "layers": [],
        }
        other_manifest_bytes = _canonical(other_manifest)
        other_manifest_digest = _digest(other_manifest_bytes)
        (blobs / other_manifest_digest.split(":", 1)[1]).write_bytes(
            other_manifest_bytes
        )
        manifests.append(
            {
                "mediaType": MANIFEST_MEDIA_TYPE,
                "digest": other_manifest_digest,
                "size": len(other_manifest_bytes),
                "platform": {"architecture": other_arch, "os": os_name},
            }
        )
    index = {
        "schemaVersion": 2,
        "mediaType": INDEX_MEDIA_TYPE,
        "manifests": manifests,
        "annotations": annotations,
    }
    index_bytes = _canonical(index)
    (target / "index.json").write_bytes(index_bytes)
    return {
        "index": _digest(index_bytes),
        "manifest": manifest_digest,
        "config": config_digest,
        "layers": ",".join(d["digest"] for d in layer_descriptors),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", type=Path)
    parser.add_argument("--arch", default="amd64", choices=["amd64", "arm64"])
    parser.add_argument("--version", default="1.0.0")
    parser.add_argument("--os", default="linux", dest="os_name")
    parser.add_argument("--layers", type=int, default=1)
    parser.add_argument("--multi-arch", action="store_true")
    args = parser.parse_args()
    target = args.target / f"app-{args.version}-{args.arch}"
    if target.exists():
        import shutil

        shutil.rmtree(target)
    digests = build_layout(
        target,
        args.arch,
        args.version,
        os_name=args.os_name,
        layer_payloads=[
            f"layer-{position} for {args.arch} {args.version}".encode()
            for position in range(args.layers)
        ],
        multi_arch=args.multi_arch,
    )
    print(json.dumps({"target": str(target), **digests}, indent=2))


if __name__ == "__main__":
    main()
