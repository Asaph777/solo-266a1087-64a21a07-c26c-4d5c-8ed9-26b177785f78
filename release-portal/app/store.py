"""Persistent OCI distribution layout plus release bookkeeping.

Layout on disk (``data_dir``)::

    oci-layout                imageLayoutVersion 1.0.0
    blobs/sha256/<hex>        content-addressed blobs
    index.json                registry-style index of published tags
    portal/state.json         release bookkeeping (atomic JSON)
    portal/articles/<key>/    verified artifacts (source of truth to re-publish)
    work/                     scratch space for uploads

Publishing only ever adds blobs and atomically rewrites ``index.json``; a
failure therefore leaves the previous tag resolution untouched.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import os
import shutil
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from .config import Config
from .layout import DirectorySource, LayoutSource
from .oci import (
    INDEX_MEDIA_TYPE,
    MANIFEST_MEDIA_TYPE,
    VerificationReport,
    blob_file,
    hash_file,
    load_json_bytes,
    make_digest,
    parse_digest,
    verify_layout,
)
from .util import atomic_write_bytes, atomic_write_json, json_bytes, utcnow
from .versions import compare_versions, parse_version

STATE_VERSION = 1
TAG_ANNOTATION = "org.opencontainers.image.ref.name"
CREATED_ANNOTATION = "org.opencontainers.image.created"
VERSION_ANNOTATION = "org.opencontainers.image.version"
class StoreError(Exception):
    """A publish attempt failed; the previous tag stays in place."""


@dataclass
class StoredArtifact:
    arch: str
    version: str
    manifest_digest: str
    manifest_size: int
    config_digest: str | None
    platform: dict[str, Any]
    index_digest: str
    artifact_key: str
    origin_name: str
    verified_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "arch": self.arch,
            "version": self.version,
            "manifestDigest": self.manifest_digest,
            "manifestSize": self.manifest_size,
            "configDigest": self.config_digest,
            "platform": self.platform,
            "indexDigest": self.index_digest,
            "artifactKey": self.artifact_key,
            "originName": self.origin_name,
            "verifiedAt": self.verified_at,
        }

    @classmethod
    def from_dict(cls, doc: dict[str, Any]) -> "StoredArtifact":
        return cls(
            arch=doc["arch"],
            version=doc["version"],
            manifest_digest=doc["manifestDigest"],
            manifest_size=int(doc["manifestSize"]),
            config_digest=doc.get("configDigest"),
            platform=dict(doc.get("platform") or {}),
            index_digest=doc["indexDigest"],
            artifact_key=doc.get("artifactKey", ""),
            origin_name=doc.get("originName", ""),
            verified_at=doc.get("verifiedAt", ""),
        )


def _empty_state() -> dict[str, Any]:
    return {
        "stateVersion": STATE_VERSION,
        "current": None,
        "versions": {},
        "attempts": [],
        "updatedAt": utcnow(),
    }


def _write_state_unlocked(store: "Store", state: dict[str, Any]) -> None:
    state["updatedAt"] = utcnow()
    atomic_write_json(store.state_path, state)


class Store:
    """All reads/writes against the OCI layout and the state file."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.root = cfg.data_dir
        self.portal_dir = self.root / "portal"
        self.state_path = self.portal_dir / "state.json"
        self.articles_dir = self.portal_dir / "articles"
        self.work_dir = cfg.data_dir / "work"
        self._lock_path = self.portal_dir / ".lock"
        # Re-entrancy guard: a single request may legitimately nest locks
        # (ingest -> publish -> record_attempt).  flock() is per open file
        # description, so nesting without this would deadlock the thread.
        self._lock_state = threading.local()

    # -- setup -------------------------------------------------------------
    def initialise(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "blobs" / "sha256").mkdir(parents=True, exist_ok=True)
        self.portal_dir.mkdir(parents=True, exist_ok=True)
        self.articles_dir.mkdir(parents=True, exist_ok=True)
        self.work_dir.mkdir(parents=True, exist_ok=True)
        marker = self.root / "oci-layout"
        if not marker.exists():
            atomic_write_bytes(
                marker,
                json_bytes({"imageLayoutVersion": "1.0.0"}),
            )
        if not (self.root / "index.json").exists():
            atomic_write_json(
                self.root / "index.json",
                {
                    "schemaVersion": 2,
                    "mediaType": INDEX_MEDIA_TYPE,
                    "manifests": [],
                },
            )
        if not self.state_path.exists():
            atomic_write_json(self.state_path, _empty_state())

    @contextlib.contextmanager
    def lock(self, exclusive: bool = True) -> Iterator[None]:
        """Advisory file lock so multiple workers agree on tag transitions.

        Re-entrant within a thread: nested ``with store.lock()`` blocks reuse
        the outermost lock instead of deadlocking.
        """

        depth = getattr(self._lock_state, "depth", 0)
        if depth:
            self._lock_state.depth = depth + 1
            try:
                yield
            finally:
                self._lock_state.depth -= 1
            return
        self.portal_dir.mkdir(parents=True, exist_ok=True)
        with self._lock_path.open("a+b") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
            self._lock_state.depth = 1
            try:
                yield
            finally:
                self._lock_state.depth = 0
                fcntl.flock(handle, fcntl.LOCK_UN)

    # -- state -------------------------------------------------------------
    def read_state(self) -> dict[str, Any]:
        try:
            raw = self.state_path.read_bytes()
        except FileNotFoundError:
            return _empty_state()
        try:
            doc = load_json_bytes(raw)
        except (ValueError, OSError):
            raise StoreError("状态文件损坏，无法读取")
        if not isinstance(doc, dict) or doc.get("stateVersion") != STATE_VERSION:
            raise StoreError("状态文件版本不受支持")
        doc.setdefault("versions", {})
        doc.setdefault("attempts", [])
        return doc

    def write_state(self, state: dict[str, Any]) -> None:
        _write_state_unlocked(self, state)

    # -- index -------------------------------------------------------------
    def read_index(self) -> dict[str, Any]:
        path = self.root / "index.json"
        try:
            doc = load_json_bytes(path.read_bytes())
        except FileNotFoundError:
            return {"schemaVersion": 2, "mediaType": INDEX_MEDIA_TYPE, "manifests": []}
        except (ValueError, OSError) as exc:
            raise StoreError(f"index.json 无法解析：{exc}")
        if not isinstance(doc, dict):
            raise StoreError("index.json 不是 JSON 对象")
        doc.setdefault("manifests", [])
        return doc

    def write_index(self, index: dict[str, Any]) -> None:
        atomic_write_json(self.root / "index.json", index)

    def tag_descriptors(self, index: dict[str, Any]) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        for descriptor in index.get("manifests") or []:
            if not isinstance(descriptor, dict):
                continue
            annotations = descriptor.get("annotations") or {}
            if not isinstance(annotations, dict):
                continue
            tag = annotations.get(TAG_ANNOTATION)
            if isinstance(tag, str) and tag:
                result[tag] = descriptor
        return result

    # -- blob store --------------------------------------------------------
    def has_blob(self, digest: str) -> bool:
        try:
            path = blob_file(self.root, digest)
        except ValueError:
            return False
        return path.is_file()

    def blob_size(self, digest: str) -> int | None:
        try:
            path = blob_file(self.root, digest)
            return path.stat().st_size
        except (ValueError, OSError):
            return None

    def add_blob_bytes(self, data: bytes) -> str:
        digest = make_digest("sha256", data)
        target = blob_file(self.root, digest)
        if not target.is_file():
            atomic_write_bytes(target, data)
        return digest

    def add_blob_file(self, source: Path, digest: str, size: int) -> None:
        target = blob_file(self.root, digest)
        if target.is_file() and target.stat().st_size == size:
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.parent / f".tmp-{uuid.uuid4().hex}"
        try:
            shutil.copyfile(source, tmp)
            os.chmod(tmp, 0o644)
            if tmp.stat().st_size != size:
                raise StoreError(f"复制 {digest} 时大小发生变化")
            os.replace(tmp, target)
        finally:
            if tmp.exists():
                with contextlib.suppress(OSError):
                    tmp.unlink()
        # Re-hash the freshly written blob (streamed, so layers never have to
        # fit in memory) so a corrupt copy is caught before publication.
        self._rehash_written(target, digest)

    def _rehash_written(self, target: Path, digest: str) -> None:
        parsed = parse_digest(digest)
        if parsed is None:
            with contextlib.suppress(OSError):
                target.unlink()
            raise StoreError(f"非法摘要 {digest!r}")
        try:
            actual, _ = hash_file(target, parsed[0], self.cfg.max_blob_bytes)
        except (OSError, ValueError) as exc:
            with contextlib.suppress(OSError):
                target.unlink()
            raise StoreError(f"写入 {digest} 后无法校验：{exc}") from exc
        if actual != parsed[1]:
            with contextlib.suppress(OSError):
                target.unlink()
            raise StoreError(f"写入 {digest} 后摘要不一致")

    # -- artifact staging --------------------------------------------------
    def new_work_dir(self) -> Path:
        path = self.work_dir / f"upload-{uuid.uuid4().hex}"
        path.mkdir(parents=True)
        return path

    def cleanup_work_dir(self, path: Path) -> None:
        if str(path.resolve()).startswith(str(self.work_dir.resolve())):
            shutil.rmtree(path, ignore_errors=True)

    def artifact_dir_for(self, version: str, arch: str) -> Path:
        return self.articles_dir / f"{version}-{arch}"

    def _stream_to_file(
        self, chunks: Any, destination: Path, digest: str, size: int
    ) -> None:
        """Write ``chunks`` to ``destination`` while checking size and digest.

        Any mismatch removes the partially written file and raises
        :class:`StoreError`, so a truncated or altered source is never kept.
        """

        parsed = parse_digest(digest)
        if parsed is None:
            raise StoreError(f"非法摘要 {digest!r}")
        algorithm, expected_hex = parsed
        hasher = hashlib.new(algorithm)
        total = 0
        try:
            with destination.open("wb") as handle:
                try:
                    for chunk in chunks:
                        total += len(chunk)
                        if total > self.cfg.max_blob_bytes:
                            raise StoreError(
                                f"{digest} 超过允许大小，已中止写入"
                            )
                        hasher.update(chunk)
                        handle.write(chunk)
                except OSError as exc:
                    raise StoreError(f"写入 {digest} 失败：{exc}") from exc
                handle.flush()
                os.fsync(handle.fileno())
            if total != size:
                raise StoreError(
                    f"{digest} 大小不符（清单 {size}，实际 {total}）"
                )
            if hasher.hexdigest() != expected_hex:
                raise StoreError(f"{digest} 摘要不符，留存内容已丢弃")
            os.chmod(destination, 0o644)
        except BaseException:
            with contextlib.suppress(OSError):
                destination.unlink()
            raise

    def _discard_new_blob(self, digest: str, size: int) -> None:
        """Remove a blob that this failed ingest newly added to the store."""

        try:
            target = blob_file(self.root, digest)
        except ValueError:
            return
        with contextlib.suppress(OSError):
            if target.is_file() and target.stat().st_size == size:
                target.unlink()

    def record_artifact(
        self,
        report: VerificationReport,
        version: str,
        arch: str,
        origin_name: str,
        source: LayoutSource | None = None,
    ) -> StoredArtifact:
        """Retain a verified layout in the article store and blob store.

        Bytes are streamed from the original directory or uncompressed tar, so
        an archived artifact never needs a second full unpacked copy.  Only
        objects that verified as ``ok`` are retained.  Each retained blob is
        hashed while it is written and re-hashed after the commit; a size or
        digest mismatch aborts the ingest and leaves no partial artifact.
        """

        assert report.ok and report.arch == arch
        layout = source or DirectorySource(report.root)
        destination = self.artifact_dir_for(version, arch)
        staging = self.articles_dir / f".tmp-{uuid.uuid4().hex}"
        staging.mkdir(parents=True)
        retained: list[tuple[str, int]] = []
        committed: list[tuple[str, int]] = []
        try:
            (staging / "blobs" / "sha256").mkdir(parents=True, exist_ok=True)
            # Stream only verified, reachable blobs into the retained layout,
            # checking the bytes actually written against the descriptor.
            for obj in report.objects:
                parsed = parse_digest(obj.digest)
                if obj.status != "ok" or parsed is None:
                    continue
                relative = f"blobs/{parsed[0]}/{parsed[1]}"
                if obj.expected_size is None:
                    raise StoreError(f"{obj.digest} 缺少预期大小")
                dst = blob_file(staging, obj.digest)
                dst.parent.mkdir(parents=True, exist_ok=True)
                try:
                    self._stream_to_file(
                        layout.iter_chunks(relative),
                        dst,
                        obj.digest,
                        obj.expected_size,
                    )
                except (OSError, ValueError) as exc:
                    raise StoreError(f"写入 {obj.digest} 失败：{exc}") from exc
                retained.append((obj.digest, obj.expected_size))
            try:
                index_bytes = layout.read_bytes("index.json", self.cfg.max_json_bytes)
            except (OSError, ValueError) as exc:
                raise StoreError(f"无法留存 index.json：{exc}") from exc
            if report.index_digest and make_digest("sha256", index_bytes) != report.index_digest:
                raise StoreError("index.json 在核验后发生变化")
            atomic_write_bytes(staging / "index.json", index_bytes)
            marker = layout.read_bytes("oci-layout", self.cfg.max_json_bytes)
            atomic_write_bytes(staging / "oci-layout", marker)
            atomic_write_json(
                staging / "artifact.json",
                {
                    "version": version,
                    "arch": arch,
                    "originName": origin_name,
                    "manifestDigest": report.manifest_digest,
                    "configDigest": report.config_digest,
                    "indexDigest": report.index_digest,
                    "platform": report.platform,
                    "verifiedAt": utcnow(),
                },
            )
            # Commit blobs into the shared content-addressed store only after
            # the retained layout is complete.
            for digest, size in retained:
                if self.has_blob(digest):
                    continue  # Shared with an earlier artifact: never remove.
                self.add_blob_file(blob_file(staging, digest), digest, size)
                committed.append((digest, size))
            if destination.exists():
                shutil.rmtree(destination)
            os.replace(staging, destination)
        except BaseException:
            # The retained copy is discarded with ``staging``; also drop the
            # blobs this ingest added to the shared store so a failed ingest
            # leaves no partial trace behind.
            for digest, size in committed:
                self._discard_new_blob(digest, size)
            raise
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
        # Each manifest points at exactly one config blob.
        manifest_path = blob_file(destination, report.manifest_digest or "")
        config_digest: str | None = None
        if report.manifest_digest and manifest_path.is_file():
            try:
                manifest_doc = load_json_bytes(manifest_path.read_bytes())
                candidate = (
                    manifest_doc.get("config") if isinstance(manifest_doc, dict) else None
                )
                if isinstance(candidate, dict) and parse_digest(candidate.get("digest")):
                    config_digest = candidate["digest"]
            except (OSError, ValueError):
                config_digest = None
        return StoredArtifact(
            arch=arch,
            version=version,
            manifest_digest=report.manifest_digest or "",
            manifest_size=report.manifest_size or 0,
            config_digest=config_digest or report.config_digest,
            platform=dict(report.platform or {}),
            index_digest=report.index_digest or "",
            artifact_key=f"{version}-{arch}",
            origin_name=origin_name,
            verified_at=utcnow(),
        )

    def artifact_source(self, version: str, arch: str) -> Path | None:
        path = self.artifact_dir_for(version, arch)
        return path if (path / "artifact.json").is_file() else None

    def verify_artifact_dir(self, path: Path) -> VerificationReport:
        return verify_layout(
            path, self.cfg.max_blob_bytes, self.cfg.max_json_bytes
        )

    # -- publish -----------------------------------------------------------
    def build_publish_index(
        self,
        version: str,
        artifacts: dict[str, dict[str, Any]],
        tag: str,
    ) -> tuple[dict[str, Any], list[str]]:
        """Compose a nested OCI index for one version.

        Returns the index document and the list of blob digests it references
        (manifest + config + every layer), which must already be in the store.
        All referenced blobs are re-checked here so publication cannot point a
        tag at an object that has silently gone missing.
        """

        descriptors: list[dict[str, Any]] = []
        required: list[str] = []
        sized: dict[str, int] = {}

        def require(digest: Any, size: Any, label: str) -> None:
            if parse_digest(digest) is None or not isinstance(size, int) or size < 0:
                raise StoreError(f"版本 {version} 的 {label} 描述符非法")
            if not self.has_blob(digest):
                raise StoreError(f"版本 {version} 的 {label} {digest} 不在对象库中")
            actual = self.blob_size(digest)
            if actual != size:
                raise StoreError(
                    f"版本 {version} 的 {label} {digest} 大小不符"
                    f"（记录 {size}，实际 {actual}）"
                )
            required.append(digest)
            sized[digest] = size

        for arch in self.cfg.arches:
            entry = artifacts.get(arch)
            if entry is None:
                raise StoreError(f"版本 {version} 缺少 {arch} 架构")
            manifest_digest = entry["manifestDigest"]
            manifest_size = int(entry["manifestSize"])
            require(manifest_digest, manifest_size, f"{arch} 清单")
            try:
                manifest_doc = load_json_bytes(
                    blob_file(self.root, manifest_digest).read_bytes()
                )
            except (OSError, ValueError) as exc:
                raise StoreError(
                    f"版本 {version} 的 {arch} 清单无法读取：{exc}"
                )
            if not isinstance(manifest_doc, dict):
                raise StoreError(f"版本 {version} 的 {arch} 清单不是 JSON 对象")
            config_desc = manifest_doc.get("config") or {}
            if not isinstance(config_desc, dict):
                raise StoreError(f"版本 {version} 的 {arch} 清单缺少 config")
            require(config_desc.get("digest"), config_desc.get("size"), f"{arch} config")
            layers = manifest_doc.get("layers")
            if not isinstance(layers, list):
                raise StoreError(f"版本 {version} 的 {arch} 清单缺少 layers")
            for position, layer in enumerate(layers):
                if not isinstance(layer, dict):
                    raise StoreError(
                        f"版本 {version} 的 {arch} 第 {position} 层描述符非法"
                    )
                require(
                    layer.get("digest"),
                    layer.get("size"),
                    f"{arch} 第 {position} 层",
                )
            platform = {
                key: value
                for key, value in (entry.get("platform") or {}).items()
                if key != "architecture"
            }
            platform.setdefault("os", "linux")
            descriptor = {
                "mediaType": MANIFEST_MEDIA_TYPE,
                "digest": manifest_digest,
                "size": manifest_size,
                "platform": {"architecture": arch, **platform},
            }
            descriptors.append(descriptor)
        document = {
            "schemaVersion": 2,
            "mediaType": INDEX_MEDIA_TYPE,
            "manifests": descriptors,
            "annotations": {
                VERSION_ANNOTATION: version,
                "org.opencontainers.image.ref.name": tag,
                CREATED_ANNOTATION: utcnow(),
            },
        }
        return document, required

    def publish_version(
        self,
        version: str,
        artifacts: dict[str, dict[str, Any]],
        reason: str = "auto",
    ) -> dict[str, Any]:
        """Atomically point the configured tag at ``version``.

        The caller must hold the exclusive lock.  On any failure the previous
        ``index.json`` is left untouched, so the current tag keeps resolving
        to the old image.
        """

        tag = self.cfg.tag
        state = self.read_state()
        current = state.get("current")
        if current:
            current_version = current.get("version")
            if (
                parse_version(current_version) is not None
                and compare_versions(version, current_version) < 0
            ):
                raise StoreError(
                    f"拒绝将标签回退到较低版本 {version}（当前 {current_version}）"
                )
        index_path = self.root / "index.json"
        try:
            previous_index_bytes = index_path.read_bytes()
        except OSError:
            previous_index_bytes = None
        document, required = self.build_publish_index(version, artifacts, tag)
        index_digest = self.add_blob_bytes(json_bytes(document))
        size = self.blob_size(index_digest)
        assert size is not None
        index = self.read_index()
        descriptors = [
            descriptor
            for descriptor in index.get("manifests") or []
            if not (
                isinstance(descriptor, dict)
                and (descriptor.get("annotations") or {}).get(TAG_ANNOTATION) == tag
            )
        ]
        descriptors.append(
            {
                "mediaType": INDEX_MEDIA_TYPE,
                "digest": index_digest,
                "size": size,
                "annotations": {
                    TAG_ANNOTATION: tag,
                    VERSION_ANNOTATION: version,
                    CREATED_ANNOTATION: utcnow(),
                },
            }
        )
        index["manifests"] = descriptors
        index["schemaVersion"] = 2
        index["mediaType"] = INDEX_MEDIA_TYPE
        # Make sure the blob actually landed before we commit the tag move.
        if self.blob_size(index_digest) != size or self.blob_size(index_digest) is None:
            raise StoreError(f"发布索引 {index_digest} 写入后校验失败")
        # The single atomic rename is the commit point for the tag move.
        self.write_index(index)
        previous = current
        state["current"] = {
            "tag": tag,
            "version": version,
            "indexDigest": index_digest,
            "indexSize": size,
            "publishedAt": utcnow(),
            "reason": reason,
            "arches": [a for a in self.cfg.arches if a in artifacts],
        }
        history = state.setdefault("history", [])
        history.append(
            {
                "tag": tag,
                "version": version,
                "indexDigest": index_digest,
                "publishedAt": state["current"]["publishedAt"],
                "reason": reason,
                "previousVersion": (previous or {}).get("version"),
            }
        )
        state["history"] = history[-100:]
        try:
            self.write_state(state)
        except OSError as exc:
            # index.json now points at the new version but our bookkeeping did
            # not record it.  Restore the exact previous index bytes so the
            # tag keeps resolving to the previous image.
            try:
                if previous_index_bytes is not None:
                    atomic_write_bytes(index_path, previous_index_bytes)
            except OSError:
                pass
            raise StoreError(f"写入发布状态失败：{exc}") from exc
        return state["current"]

    # -- attempts ----------------------------------------------------------
    def record_attempt(
        self,
        version: str,
        arch: str,
        origin_name: str,
        report: VerificationReport | None,
        outcome: str,
        detail: str | None = None,
        publish_error: str | None = None,
    ) -> None:
        with self.lock():
            state = self.read_state()
            attempts = state.setdefault("attempts", [])
            attempts.append(
                {
                    "version": version,
                    "arch": arch,
                    "originName": origin_name,
                    "outcome": outcome,
                    "detail": detail,
                    "publishError": publish_error,
                    "at": utcnow(),
                    "objects": [
                        {
                            "digest": obj.digest,
                            "kind": obj.kind,
                            "status": obj.status,
                            "detail": obj.detail,
                            "expectedSize": obj.expected_size,
                            "actualSize": obj.actual_size,
                        }
                        for obj in (report.objects if report else [])
                    ],
                    "errors": list(report.errors) if report else [],
                }
            )
            state["attempts"] = attempts[-200:]
            self.write_state(state)

    # -- version view ------------------------------------------------------
    def version_view(self, state: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        state = state or self.read_state()
        current = state.get("current") or {}
        current_version = current.get("version")
        versions = state.get("versions") or {}
        rows: list[dict[str, Any]] = []
        for version in sorted(versions, key=self._sort_key, reverse=True):
            entry = versions[version]
            arch_entries = entry.get("arches") or {}
            missing = [a for a in self.cfg.arches if a not in arch_entries]
            is_current = current_version == version
            lower = bool(
                current_version
                and parse_version(current_version) is not None
                and parse_version(version) is not None
                and compare_versions(version, current_version) < 0
            )
            rows.append(
                {
                    "version": version,
                    "arches": {
                        arch: arch_entries.get(arch) for arch in self.cfg.arches
                    },
                    "present": [a for a in self.cfg.arches if a in arch_entries],
                    "missing": missing,
                    "complete": not missing,
                    "published": is_current,
                    "isCurrent": is_current,
                    "belowCurrent": lower and not is_current,
                    "publishError": entry.get("publishError"),
                    "lastAttemptAt": entry.get("updatedAt"),
                }
            )
        return rows

    @staticmethod
    def _sort_key(version: str) -> tuple[int, ...]:
        parsed = parse_version(version)
        return parsed.parts if parsed else (0,)

    def attempts_for(self, version: str, limit: int = 10) -> list[dict[str, Any]]:
        state = self.read_state()
        items = [a for a in state.get("attempts", []) if a.get("version") == version]
        return list(reversed(items[-limit:]))

    def current_index_document(self) -> tuple[dict[str, Any], str] | None:
        state = self.read_state()
        current = state.get("current")
        if not current:
            return None
        index_digest = current.get("indexDigest")
        if not isinstance(index_digest, str):
            return None
        try:
            path = blob_file(self.root, index_digest)
            raw = path.read_bytes()
        except (ValueError, OSError):
            return None
        try:
            document = load_json_bytes(raw)
        except ValueError:
            return None
        if not isinstance(document, dict):
            return None
        return document, index_digest
