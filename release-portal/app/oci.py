"""Reading and verifying an OCI image layout.

The verifier is deliberately strict: every descriptor must resolve to a blob
whose size and digest match, JSON documents must parse (duplicate keys are
rejected), and the image must describe exactly one of the supported
architectures.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import normalize_arch
from .layout import DirectorySource, LayoutError, LayoutSource

INDEX_MEDIA_TYPE = "application/vnd.oci.image.index.v1+json"
MANIFEST_MEDIA_TYPE = "application/vnd.oci.image.manifest.v1+json"
CONFIG_MEDIA_TYPES = {
    "application/vnd.oci.image.config.v1+json",
    "application/vnd.docker.container.image.v1+json",
}
LAYER_MEDIA_TYPES = {
    "application/vnd.oci.image.layer.v1.tar",
    "application/vnd.oci.image.layer.v1.tar+gzip",
    "application/vnd.oci.image.layer.v1.tar+zstd",
    "application/vnd.oci.image.layer.nondistributable.v1.tar",
    "application/vnd.oci.image.layer.nondistributable.v1.tar+gzip",
    "application/vnd.oci.image.layer.nondistributable.v1.tar+zstd",
    "application/vnd.docker.image.rootfs.diff.tar.gzip",
    "application/vnd.docker.image.rootfs.foreign.diff.tar.gzip",
}
_HEX_LENGTH = {"sha256": 64, "sha512": 128}

STATUS_OK = "ok"
STATUS_MISSING = "missing"
STATUS_SIZE = "size_mismatch"
STATUS_DIGEST = "digest_mismatch"
STATUS_READ = "unreadable"
STATUS_BAD_REF = "invalid_descriptor"


class _DuplicateKey(ValueError):
    pass


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    document: dict[str, Any] = {}
    for key, value in pairs:
        if key in document:
            raise _DuplicateKey(f"JSON 对象包含重复键 {key!r}")
        document[key] = value
    return document


def load_json_bytes(data: bytes) -> Any:
    return json.loads(
        data.decode("utf-8"), object_pairs_hook=_no_duplicate_keys
    )


def parse_digest(value: Any) -> tuple[str, str] | None:
    """Return ``(algorithm, hex)`` for a valid digest string, else ``None``."""

    if not isinstance(value, str) or value.count(":") != 1:
        return None
    algorithm, hexdigest = value.split(":", 1)
    algorithm = algorithm.lower()
    expected = _HEX_LENGTH.get(algorithm)
    if expected is None or len(hexdigest) != expected:
        return None
    if any(ch not in "0123456789abcdef" for ch in hexdigest.lower()):
        return None
    return algorithm, hexdigest.lower()


def make_digest(algorithm: str, data: bytes) -> str:
    return f"{algorithm}:{hashlib.new(algorithm, data).hexdigest()}"


def blob_path(root: Path, algorithm: str, hexdigest: str) -> Path:
    return root / "blobs" / algorithm / hexdigest


def hash_stream(chunks: Any, algorithm: str, limit: int) -> tuple[str, int]:
    hasher = hashlib.new(algorithm)
    total = 0
    for chunk in chunks:
        total += len(chunk)
        if total > limit:
            raise ValueError(f"blob 超过允许大小 {limit} 字节")
        hasher.update(chunk)
    return hasher.hexdigest(), total


def hash_file(path: Path, algorithm: str, limit: int) -> tuple[str, int]:
    with path.open("rb") as handle:
        return hash_stream(
            iter(lambda: handle.read(1024 * 1024), b""), algorithm, limit
        )


@dataclass
class ObjectReport:
    digest: str
    kind: str
    path: str | None
    status: str
    expected_size: int | None = None
    actual_size: int | None = None
    detail: str | None = None
    referenced_by: list[str] = field(default_factory=list)


@dataclass
class VerificationReport:
    root: Path
    ok: bool
    arch: str | None = None
    platform: dict[str, Any] | None = None
    manifest_digest: str | None = None
    manifest_size: int | None = None
    config_digest: str | None = None
    index_digest: str | None = None
    index_size: int | None = None
    objects: list[ObjectReport] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    checks: list[str] = field(default_factory=list)
    version_annotation: str | None = None

    def summary(self) -> str:
        if self.ok:
            return "所有对象均存在且摘要一致"
        return "；".join(self.errors[:5]) or "核验失败"


def find_layout_root(base: Path) -> Path:
    """Locate the directory that holds ``oci-layout``.

    Uploads may be a bare layout or a tarball that wrapped the layout in a
    single top-level directory, so a one-level search is performed.
    """

    base = base.resolve()
    if (base / "oci-layout").is_file():
        return base
    if not base.is_dir():
        raise LayoutError("上传内容不是目录")
    children = [
        entry
        for entry in base.iterdir()
        if entry.is_dir() and not entry.name.startswith(".")
    ]
    matches = [entry for entry in children if (entry / "oci-layout").is_file()]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise LayoutError("上传内容包含多个 OCI 布局目录，无法确定使用哪一个")
    if (base / "index.json").is_file():
        # Allow an index.json without oci-layout; verification will report the
        # missing marker as an error.
        return base
    raise LayoutError("未找到 OCI 布局（缺少 oci-layout 标记或 index.json）")


def _descriptor_error(descriptor: Any) -> str | None:
    if not isinstance(descriptor, dict):
        return "descriptor 不是对象"
    media_type = descriptor.get("mediaType")
    if not isinstance(media_type, str) or not media_type:
        return "descriptor 缺少 mediaType"
    if parse_digest(descriptor.get("digest")) is None:
        return f"descriptor 的 digest 非法：{descriptor.get('digest')!r}"
    size = descriptor.get("size")
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        return "descriptor 的 size 非法"
    return None


def _platform_arch(descriptor: dict[str, Any]) -> str | None:
    platform = descriptor.get("platform")
    if not isinstance(platform, dict):
        return None
    return normalize_arch(platform.get("architecture"))


class _Verifier:
    def __init__(
        self,
        source: LayoutSource,
        max_blob_bytes: int,
        max_json_bytes: int,
        archive_error: str | None = None,
    ):
        self.source = source
        self.root = source.root
        self.max_blob_bytes = max_blob_bytes
        self.max_json_bytes = max_json_bytes
        self.report = VerificationReport(root=self.root, ok=False)
        self._archive_error = archive_error
        self._objects: dict[str, ObjectReport] = {}
        self._blob_cache: dict[str, tuple[bool, bytes | None]] = {}
        self._image_manifests: list[dict[str, Any]] = []
        self._config_arches: set[str] = set()

    # -- object accounting -------------------------------------------------
    def _record(
        self,
        descriptor: dict[str, Any],
        kind: str,
        referrer: str,
    ) -> ObjectReport:
        digest = str(descriptor.get("digest"))
        parsed = parse_digest(digest)
        size = descriptor.get("size")
        if parsed is None or not isinstance(size, int):
            obj = ObjectReport(
                digest=digest,
                kind=kind,
                path=None,
                status=STATUS_BAD_REF,
                expected_size=size if isinstance(size, int) else None,
                detail="descriptor 字段非法",
                referenced_by=[referrer],
            )
            self.report.objects.append(obj)
            return obj
        algorithm, hexdigest = parsed
        canonical = f"{algorithm}:{hexdigest}"
        existing = self._objects.get(canonical)
        if existing is not None:
            if referrer not in existing.referenced_by:
                existing.referenced_by.append(referrer)
            return existing
        relative = f"blobs/{algorithm}/{hexdigest}"
        path = blob_path(self.root, algorithm, hexdigest)
        try:
            path_label = str(path.relative_to(self.root))
        except ValueError:  # archive root is the tar file itself
            path_label = relative
        obj = ObjectReport(
            digest=canonical,
            kind=kind,
            path=path_label,
            status=STATUS_MISSING,
            expected_size=size,
            referenced_by=[referrer],
        )
        if not self.source.is_file(relative):
            obj.detail = (
                "对象缺失"
                if not self.source.exists(relative)
                else "对象不是普通文件"
            )
            self._objects[canonical] = obj
            self.report.objects.append(obj)
            return obj
        try:
            actual_hex, actual_size = self.source.hash(
                relative, algorithm, self.max_blob_bytes
            )
        except (OSError, ValueError) as exc:
            obj.status = STATUS_READ
            obj.detail = f"无法读取：{exc}"
            self._objects[canonical] = obj
            self.report.objects.append(obj)
            return obj
        obj.actual_size = actual_size
        if actual_size != size:
            obj.status = STATUS_SIZE
            obj.detail = f"大小不符：清单记录 {size} 字节，实际 {actual_size} 字节"
        elif actual_hex != hexdigest:
            obj.status = STATUS_DIGEST
            obj.detail = "内容摘要与清单不符"
        else:
            obj.status = STATUS_OK
        self._objects[canonical] = obj
        self.report.objects.append(obj)
        return obj

    def _blob_bytes(self, descriptor: dict[str, Any], kind: str, referrer: str) -> bytes | None:
        obj = self._record(descriptor, kind, referrer)
        if obj.status != STATUS_OK:
            return None
        cached = self._blob_cache.get(obj.digest)
        if cached is not None and cached[0]:
            return cached[1]
        if obj.expected_size is not None and obj.expected_size > self.max_json_bytes:
            self.report.errors.append(
                f"{kind} 对象 {obj.digest} 超过 JSON 解析上限"
            )
            return None
        algorithm, hexdigest = parse_digest(obj.digest) or ("sha256", "")
        try:
            raw = self.source.read_bytes(
                f"blobs/{algorithm}/{hexdigest}", self.max_json_bytes
            )
        except (OSError, ValueError) as exc:
            self.report.errors.append(f"无法读取 {obj.digest}：{exc}")
            return None
        self._blob_cache[obj.digest] = (True, raw)
        return raw

    def _load_json_blob(
        self, descriptor: dict[str, Any], kind: str, referrer: str
    ) -> Any | None:
        raw = self._blob_bytes(descriptor, kind, referrer)
        if raw is None:
            return None
        try:
            return load_json_bytes(raw)
        except _DuplicateKey as exc:
            self.report.errors.append(f"{kind} {descriptor.get('digest')}：{exc}")
            return None
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self.report.errors.append(
                f"{kind} {descriptor.get('digest')} 不是有效 JSON：{exc}"
            )
            return None

    # -- traversal ---------------------------------------------------------
    def run(self) -> VerificationReport:
        if self._archive_error:
            self.report.errors.append(self._archive_error)
            return self._finish()
        layout_marker = "oci-layout"
        index_name = "index.json"
        if not self.source.is_file(layout_marker):
            self.report.errors.append("缺少 oci-layout 标记文件")
        else:
            try:
                raw_marker = self.source.read_bytes(
                    layout_marker, self.max_json_bytes
                )
                marker = load_json_bytes(raw_marker)
                if not isinstance(marker, dict):
                    self.report.errors.append("oci-layout 不是 JSON 对象")
                elif marker.get("imageLayoutVersion") != "1.0.0":
                    self.report.errors.append(
                        "oci-layout 的 imageLayoutVersion 不是 1.0.0"
                    )
                else:
                    self.report.checks.append("oci-layout 标记有效")
            except (OSError, ValueError, _DuplicateKey) as exc:
                self.report.errors.append(f"oci-layout 无法解析：{exc}")
        if not self.source.is_file(index_name):
            self.report.errors.append("缺少 index.json")
            return self._finish()
        try:
            raw_index = self.source.read_bytes(index_name, self.max_json_bytes)
            top = load_json_bytes(raw_index)
        except (OSError, ValueError, _DuplicateKey) as exc:
            self.report.errors.append(f"index.json 无法解析：{exc}")
            return self._finish()
        self.report.index_digest = make_digest("sha256", raw_index)
        self.report.index_size = len(raw_index)
        self._verify_index(top, referrer="index.json")
        self._finish_arch()
        return self._finish()

    def _verify_index(self, document: Any, referrer: str) -> None:
        if (
            not isinstance(document, dict)
            or document.get("schemaVersion") != 2
        ):
            self.report.errors.append(f"{referrer} 不是 schemaVersion 2 的索引")
            return
        media_type = document.get("mediaType")
        if media_type not in (None, INDEX_MEDIA_TYPE):
            self.report.errors.append(
                f"{referrer} 的 mediaType {media_type!r} 不是 OCI 索引"
            )
            return
        annotations = document.get("annotations")
        if isinstance(annotations, dict):
            version = annotations.get("org.opencontainers.image.version")
            if isinstance(version, str):
                self.report.version_annotation = version
        descriptors = document.get("manifests")
        if not isinstance(descriptors, list) or not descriptors:
            self.report.errors.append(f"{referrer} 的 manifests 为空或不是数组")
            return
        for position, descriptor in enumerate(descriptors):
            problem = _descriptor_error(descriptor)
            if problem:
                self.report.errors.append(f"{referrer} manifests[{position}]：{problem}")
                continue
            assert isinstance(descriptor, dict)
            if descriptor["mediaType"] == MANIFEST_MEDIA_TYPE:
                self._verify_manifest(descriptor, referrer)
            elif descriptor["mediaType"] == INDEX_MEDIA_TYPE:
                nested = self._load_json_blob(descriptor, "index", referrer)
                if nested is not None:
                    self._verify_index(nested, f"index:{descriptor['digest']}")
            else:
                self._record(descriptor, "unknown", referrer)
                self.report.errors.append(
                    f"{referrer} 引用了不支持的媒体类型 {descriptor['mediaType']!r}"
                )

    def _verify_manifest(self, descriptor: dict[str, Any], referrer: str) -> None:
        self._image_manifests.append(descriptor)
        document = self._load_json_blob(descriptor, "manifest", referrer)
        if document is None:
            return
        if not isinstance(document, dict) or document.get("schemaVersion") != 2:
            self.report.errors.append(
                f"manifest {descriptor['digest']} 不是 schemaVersion 2 的清单"
            )
            return
        media_type = document.get("mediaType")
        if media_type not in (None, MANIFEST_MEDIA_TYPE):
            self.report.errors.append(
                f"manifest {descriptor['digest']} 的 mediaType 非法"
            )
            return
        config = document.get("config")
        config_problem = _descriptor_error(config)
        if config_problem:
            self.report.errors.append(
                f"manifest {descriptor['digest']} config：{config_problem}"
            )
        else:
            assert isinstance(config, dict)
            if config["mediaType"] not in CONFIG_MEDIA_TYPES:
                self.report.warnings.append(
                    f"manifest {descriptor['digest']} 使用非标准 config 类型 "
                    f"{config['mediaType']!r}"
                )
            config_document = self._load_json_blob(
                config, "config", f"manifest:{descriptor['digest']}"
            )
            if config_document is not None:
                self._check_config(descriptor, config, config_document)
        layers = document.get("layers")
        if not isinstance(layers, list):
            self.report.errors.append(
                f"manifest {descriptor['digest']} 的 layers 不是数组"
            )
            return
        for position, layer in enumerate(layers):
            problem = _descriptor_error(layer)
            if problem:
                self.report.errors.append(
                    f"manifest {descriptor['digest']} layers[{position}]：{problem}"
                )
                continue
            assert isinstance(layer, dict)
            if layer["mediaType"] not in LAYER_MEDIA_TYPES:
                self.report.warnings.append(
                    f"manifest {descriptor['digest']} layers[{position}] 使用非标准"
                    f"类型 {layer['mediaType']!r}"
                )
            self._record(layer, "layer", f"manifest:{descriptor['digest']}")

    def _check_config(
        self,
        manifest_descriptor: dict[str, Any],
        config_descriptor: dict[str, Any],
        config_document: Any,
    ) -> None:
        if not isinstance(config_document, dict):
            self.report.errors.append(
                f"config {config_descriptor['digest']} 不是 JSON 对象"
            )
            return
        if config_document.get("architecture") is not None:
            config_arch = normalize_arch(config_document.get("architecture"))
            if config_arch is None:
                self.report.errors.append(
                    f"config {config_descriptor['digest']} 的架构 "
                    f"{config_document.get('architecture')!r} 不受支持"
                )
                return
            self._config_arches.add(config_arch)
            declared = _platform_arch(manifest_descriptor)
            if declared is not None and declared != config_arch:
                self.report.errors.append(
                    f"manifest {manifest_descriptor['digest']} 声明架构 "
                    f"{declared}，但 config 记录 {config_arch}"
                )
                manifest_descriptor["_arch_conflict"] = True
                return
        # Remember which manifest describes which architecture.
        manifest_arch = _platform_arch(manifest_descriptor) or (
            normalize_arch(config_document.get("architecture"))
        )
        if manifest_arch:
            manifest_descriptor["_resolved_arch"] = manifest_arch

    def _finish_arch(self) -> None:
        resolved: list[tuple[str, dict[str, Any]]] = []
        for descriptor in self._image_manifests:
            arch = descriptor.get("_resolved_arch")
            if arch is not None:
                resolved.append((arch, descriptor))
        if any(d.get("_arch_conflict") for d in self._image_manifests):
            return
        arches = {arch for arch, _ in resolved}
        if not self._image_manifests:
            self.report.errors.append("产物中没有镜像清单")
            return
        if len(arches) > 1:
            self.report.errors.append(
                "产物包含多个架构（"
                + "、".join(sorted(arches))
                + "），每个架构应单独构建"
            )
            return
        if not arches:
            self.report.errors.append("无法从产物确定架构")
            return
        arch, descriptor = resolved[0]
        if len(self._image_manifests) > 1:
            self.report.errors.append("产物包含多个镜像清单，无法确定为单架构产物")
            return
        self.report.arch = arch
        self.report.platform = descriptor.get("platform") or {"architecture": arch}
        self.report.manifest_digest = descriptor["digest"]
        self.report.manifest_size = descriptor["size"]
        self.report.checks.append(f"架构为 {arch}")

    def _finish(self) -> VerificationReport:
        # Pull the config descriptor digest out of the verified manifest for
        # downstream copying.
        for descriptor in self._image_manifests:
            if descriptor.get("_resolved_arch") and self.report.arch:
                manifest_obj = self._objects.get(descriptor["digest"])
                if manifest_obj and manifest_obj.status == STATUS_OK:
                    cached = self._blob_cache.get(descriptor["digest"])
                    if cached and cached[1] is not None:
                        try:
                            doc = load_json_bytes(cached[1])
                            cfg = doc.get("config") if isinstance(doc, dict) else None
                            if isinstance(cfg, dict) and parse_digest(cfg.get("digest")):
                                self.report.config_digest = cfg["digest"]
                        except (ValueError, json.JSONDecodeError):
                            pass
        bad = [o for o in self.report.objects if o.status != STATUS_OK]
        counts: dict[str, int] = {}
        for obj in bad:
            counts[obj.status] = counts.get(obj.status, 0) + 1
        for status, count in sorted(counts.items()):
            label = {
                STATUS_MISSING: "缺失",
                STATUS_SIZE: "大小不符",
                STATUS_DIGEST: "摘要不符",
                STATUS_READ: "无法读取",
                STATUS_BAD_REF: "描述符非法",
            }.get(status, status)
            self.report.errors.append(f"{count} 个对象{label}")
        self.report.ok = not self.report.errors
        if self.report.ok:
            self.report.checks.append(
                f"{len(self.report.objects)} 个对象均存在且摘要一致"
            )
        self.report.objects.sort(key=lambda obj: (obj.digest, obj.kind))
        return self.report


def verify_layout(
    root: Path, max_blob_bytes: int, max_json_bytes: int
) -> VerificationReport:
    return _Verifier(DirectorySource(root), max_blob_bytes, max_json_bytes).run()


def verify_source(
    source: LayoutSource, max_blob_bytes: int, max_json_bytes: int
) -> VerificationReport:
    """Verify a layout directory or an uncompressed tar without extracting."""

    archive_error = getattr(source, "error", None)
    return _Verifier(
        source, max_blob_bytes, max_json_bytes, archive_error=archive_error
    ).run()


def blob_file(root: Path, digest: str) -> Path:
    parsed = parse_digest(digest)
    if parsed is None:
        raise ValueError(f"invalid digest {digest!r}")
    return blob_path(root, *parsed)
