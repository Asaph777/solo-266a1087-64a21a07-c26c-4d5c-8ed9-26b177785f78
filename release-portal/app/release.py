"""Release orchestration: verify a single-architecture artifact, then publish.

Rules implemented here (see README for the operator-facing description):

* Only the first artifact that verifies for a given ``(version, arch)`` is
  kept; later uploads for the same pair are rejected.
* A version is published automatically once every configured architecture is
  present.
* A slow or failing verification only blocks its own version.  Other complete
  versions keep publishing, and the shared tag only ever moves to a higher
  numeric version.
* If writing the tag fails, the previous resolution is kept and an attempt is
  recorded; re-submitting the already verified artifacts for that version
  retries publication.
"""

from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import Config
from .layout import (
    DirectorySource,
    LayoutError,
    LayoutSource,
    TarSource,
    is_uncompressed_tar,
)
from .oci import (
    VerificationReport,
    find_layout_root,
    verify_source,
)
from .store import Store, StoreError, StoredArtifact
from .util import utcnow
from .versions import Classification, compare_versions, parse_version

log = logging.getLogger(__name__)

OUTCOME_ACCEPTED = "accepted"
OUTCOME_REJECTED = "rejected"
OUTCOME_DUPLICATE = "duplicate"


@dataclass
class SubmissionResult:
    version: str
    arch: str
    outcome: str
    detail: str | None
    published: bool = False
    publish_error: str | None = None
    report: VerificationReport | None = None
    stored: StoredArtifact | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "version": self.version,
            "arch": self.arch,
            "outcome": self.outcome,
            "detail": self.detail,
            "published": self.published,
            "publishError": self.publish_error,
        }
        if self.report is not None:
            payload["verification"] = {
                "ok": self.report.ok,
                "arch": self.report.arch,
                "manifestDigest": self.report.manifest_digest,
                "manifestSize": self.report.manifest_size,
                "indexDigest": self.report.index_digest,
                "checks": self.report.checks,
                "errors": self.report.errors,
                "warnings": self.report.warnings,
                "objects": [
                    {
                        "digest": obj.digest,
                        "kind": obj.kind,
                        "status": obj.status,
                        "expectedSize": obj.expected_size,
                        "actualSize": obj.actual_size,
                        "detail": obj.detail,
                    }
                    for obj in self.report.objects
                ],
            }
        if self.stored is not None:
            payload["stored"] = self.stored.to_dict()
        return payload


class ReleaseManager:
    def __init__(self, cfg: Config, store: Store | None = None):
        self.cfg = cfg
        self.store = store or Store(cfg)
        self._pool = ThreadPoolExecutor(
            max_workers=cfg.verify_workers,
            thread_name_prefix="verify",
        )
        self._publish_lock = threading.Lock()
        self._closed = False

    # -- lifecycle ---------------------------------------------------------
    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._pool.shutdown(wait=False, cancel_futures=True)

    # -- verification ------------------------------------------------------
    def verify_directory(self, directory: Path) -> VerificationReport:
        """Verify a layout directory, or an uncompressed tar, in place."""

        try:
            source = self.open_source(directory)
        except LayoutError as exc:
            report = VerificationReport(root=Path(directory), ok=False)
            report.errors.append(str(exc))
            return report
        return self.verify_source(source)

    def open_source(self, path: Path) -> LayoutSource:
        """Open an artifact for reading without unpacking an uncompressed tar."""

        candidate = Path(path)
        if candidate.is_dir():
            return DirectorySource(find_layout_root(candidate))
        if candidate.is_file() and is_uncompressed_tar(candidate.name):
            # Scan failures are carried on the source and reported by the
            # verifier, so a truncated archive shows up as a verification
            # failure instead of an exception.
            return TarSource(candidate, self.cfg.max_uncompressed_bytes)
        raise LayoutError("仅支持 OCI 布局目录或未压缩的 .tar 归档")

    def verify_source(self, source: LayoutSource) -> VerificationReport:
        return verify_source(
            source, self.cfg.max_blob_bytes, self.cfg.max_json_bytes
        )

    def submit(
        self,
        directory: Path,
        classification: Classification,
        origin_name: str,
    ) -> SubmissionResult:
        """Verify a single artifact and ingest it."""

        version = classification.version
        arch = classification.arch
        if version is None or arch is None:
            detail = classification.reason or "无法识别版号或架构"
            return SubmissionResult(
                version=str(version) if version else "?",
                arch=arch or "?",
                outcome=OUTCOME_REJECTED,
                detail=detail,
            )
        if arch not in self.cfg.arches:
            return SubmissionResult(
                version=str(version),
                arch=arch,
                outcome=OUTCOME_REJECTED,
                detail=f"不支持的架构 {arch}",
            )
        report, source = self._verify_with_source(directory, origin_name)
        return self.ingest(version.text, arch, origin_name, report, source=source)

    def _verify_with_source(
        self, directory: Path, origin_name: str
    ) -> tuple[VerificationReport, LayoutSource | None]:
        """Open and verify one artifact, keeping the source for ingest.

        Opening the source once means an uncompressed tar is indexed a single
        time; the verified bytes are then streamed straight from the archive
        when the artifact is retained.
        """

        try:
            source = self.open_source(Path(directory))
        except LayoutError as exc:
            report = VerificationReport(root=Path(directory), ok=False)
            report.errors.append(str(exc))
            return report, None
        try:
            report = self.verify_source(source)
        except Exception as exc:  # noqa: BLE001 - one artifact must not crash
            log.exception("verifying %s failed", origin_name)
            report = VerificationReport(root=Path(directory), ok=False)
            report.errors.append(f"核验异常：{exc}")
            return report, None
        return report, source

    def submit_many(
        self, items: list[tuple[Path, Classification, str]]
    ) -> list[SubmissionResult]:
        """Verify a batch, then ingest in submission order.

        Verification runs in the worker pool by default, so one slow artifact
        does not delay verification of the others in the same batch (and never
        delays publication of already-complete versions, which the reconciler
        handles on its own thread).  Ingest stays ordered and serialized by the
        store lock, so "first verified wins" remains deterministic.
        """

        results: list[SubmissionResult] = []
        prepared: list[
            tuple[Classification, str, VerificationReport | None, LayoutSource | None]
        ] = []
        pending: list[tuple[int, Any]] = []
        for position, (directory, classification, origin_name) in enumerate(items):
            if (
                classification.version is None
                or classification.arch is None
                or classification.arch not in self.cfg.arches
            ):
                # Ingest() produces the canonical rejection message.
                prepared.append((classification, origin_name, None, None))
                continue
            if self.cfg.sync_verify:
                report, source = self._verify_with_source(directory, origin_name)
                prepared.append((classification, origin_name, report, source))
            else:
                future = self._pool.submit(
                    self._verify_with_source, directory, origin_name
                )
                pending.append((position, future))
                prepared.append((classification, origin_name, None, None))
        for position, future in pending:
            classification, origin_name, _, _ = prepared[position]
            report, source = future.result()
            prepared[position] = (classification, origin_name, report, source)
        for classification, origin_name, report, source in prepared:
            version = classification.version
            arch = classification.arch
            if version is None or arch is None or arch not in self.cfg.arches:
                results.append(
                    SubmissionResult(
                        version=str(version) if version else "?",
                        arch=arch or "?",
                        outcome=OUTCOME_REJECTED,
                        detail=classification.reason
                        or f"不支持的架构 {arch}",
                    )
                )
                continue
            results.append(
                self.ingest(
                    version.text,
                    arch,
                    origin_name,
                    report
                    if report is not None
                    else self._immediate_rejection(classification),
                    source=source,
                )
            )
        return results

    @staticmethod
    def _immediate_rejection(classification: Classification) -> VerificationReport:
        report = VerificationReport(root=Path("."), ok=False)
        report.errors.append(classification.reason or "无法识别版号或架构")
        return report

    def ingest(
        self,
        version: str,
        arch: str,
        origin_name: str,
        report: VerificationReport,
        source: LayoutSource | None = None,
    ) -> SubmissionResult:
        if not report.ok:
            self.store.record_attempt(
                version,
                arch,
                origin_name,
                report,
                OUTCOME_REJECTED,
                detail=report.summary(),
            )
            return SubmissionResult(
                version=version,
                arch=arch,
                outcome=OUTCOME_REJECTED,
                detail=report.summary(),
                report=report,
            )
        if report.arch != arch:
            detail = (
                f"文件名标注 {arch}，但产物实际是 {report.arch} 架构"
                if report.arch
                else "无法从产物确定架构"
            )
            self.store.record_attempt(
                version, arch, origin_name, report, OUTCOME_REJECTED, detail=detail
            )
            return SubmissionResult(
                version=version,
                arch=arch,
                outcome=OUTCOME_REJECTED,
                detail=detail,
                report=report,
            )
        with self.store.lock():
            state = self.store.read_state()
            entry = state.setdefault("versions", {}).setdefault(
                version, {"arches": {}, "createdAt": utcnow()}
            )
            if arch in entry.get("arches", {}):
                existing = entry["arches"][arch]
                needs_retry = bool(entry.get("publishError"))
                duplicate = SubmissionResult(
                    version=version,
                    arch=arch,
                    outcome=OUTCOME_DUPLICATE,
                    detail=(
                        f"该版本 {arch} 架构已有核验通过的产物"
                        f"（{existing.get('manifestDigest')}），保留首份"
                    ),
                    report=report,
                )
            else:
                duplicate = None
            if duplicate is None:
                try:
                    stored = self.store.record_artifact(
                        report, version, arch, origin_name, source=source
                    )
                except (OSError, StoreError) as exc:
                    self.store.record_attempt(
                        version,
                        arch,
                        origin_name,
                        report,
                        OUTCOME_REJECTED,
                        detail=f"写入对象库失败：{exc}",
                    )
                    return SubmissionResult(
                        version=version,
                        arch=arch,
                        outcome=OUTCOME_REJECTED,
                        detail=f"写入对象库失败：{exc}",
                        report=report,
                    )
                entry.setdefault("arches", {})[arch] = stored.to_dict()
                entry["updatedAt"] = utcnow()
                entry.pop("publishError", None)
                self.store.write_state(state)
                self.store.record_attempt(
                    version, arch, origin_name, report, OUTCOME_ACCEPTED
                )
        if duplicate is not None:
            # A verified artifact was resubmitted.  Normally it is ignored
            # ("first one wins"), but if this version's last publish attempt
            # failed, resubmission is how the operator retries publication.
            if not needs_retry:
                return duplicate
            retried = self.maybe_publish(version, retry=True)
            retried.outcome = OUTCOME_DUPLICATE
            retried.detail = duplicate.detail
            retried.report = report
            return retried
        return self.maybe_publish(version)

    # -- publishing --------------------------------------------------------
    def maybe_publish(
        self, version: str, retry: bool = False
    ) -> SubmissionResult:
        """Publish ``version`` if complete and numerically ahead of current."""

        parsed = parse_version(version)
        if parsed is None:
            return SubmissionResult(version, "", OUTCOME_REJECTED, "版号非法")
        with self._publish_lock:
            with self.store.lock():
                state = self.store.read_state()
                entry = (state.get("versions") or {}).get(version)
                if not entry:
                    return SubmissionResult(
                        version, "", OUTCOME_REJECTED, "版本不存在"
                    )
                arches = entry.get("arches") or {}
                missing = [a for a in self.cfg.arches if a not in arches]
                if missing:
                    return SubmissionResult(
                        version,
                        "",
                        OUTCOME_ACCEPTED,
                        "缺少架构：" + "、".join(missing),
                    )
                current = state.get("current") or {}
                current_version = current.get("version")
                if current_version and compare_versions(version, current_version) < 0:
                    return SubmissionResult(
                        version,
                        "",
                        OUTCOME_ACCEPTED,
                        f"当前标签已指向更高版本 {current_version}，保持不回退",
                    )
                if current_version == version and not retry:
                    return SubmissionResult(
                        version,
                        "",
                        OUTCOME_ACCEPTED,
                        "该版本已发布",
                        published=True,
                    )
                try:
                    # Re-verify the stored artifacts before publishing so a
                    # blob that vanished from disk cannot reach the tag.
                    for arch in self.cfg.arches:
                        source = self.store.artifact_source(version, arch)
                        if source is None:
                            raise StoreError(f"{arch} 架构的产物目录缺失")
                        if not self.store.verify_artifact_dir(source).ok:
                            raise StoreError(
                                f"{arch} 架构的已存产物核验失败"
                            )
                    self.store.publish_version(
                        version, arches, reason="retry" if retry else "auto"
                    )
                except (StoreError, OSError) as exc:
                    # Book-keeping failures must not raise: the important
                    # invariant is that the on-disk tag still resolves to the
                    # previous version, which publish_version guarantees.
                    try:
                        state = self.store.read_state()
                        version_entry = state.setdefault(
                            "versions", {}
                        ).setdefault(
                            version, {"arches": {}, "createdAt": utcnow()}
                        )
                        version_entry["publishError"] = str(exc)
                        version_entry["updatedAt"] = utcnow()
                        self.store.write_state(state)
                        self.store.record_attempt(
                            version,
                            "",
                            "",
                            None,
                            "publish-failed",
                            detail=f"发布写入失败，沿用现行标签：{exc}",
                            publish_error=str(exc),
                        )
                    except (StoreError, OSError):
                        log.exception("could not record publish failure")
                    return SubmissionResult(
                        version,
                        "",
                        OUTCOME_ACCEPTED,
                        f"发布写入失败，沿用现行标签：{exc}",
                        publish_error=str(exc),
                    )
        return SubmissionResult(
            version,
            "",
            OUTCOME_ACCEPTED,
            f"已发布 {version}",
            published=True,
        )

    def retry_publish(self, version: str) -> SubmissionResult:
        state = self.store.read_state()
        entry = (state.get("versions") or {}).get(version)
        if not entry:
            return SubmissionResult(version, "", OUTCOME_REJECTED, "版本不存在")
        missing = [a for a in self.cfg.arches if a not in (entry.get("arches") or {})]
        if missing:
            return SubmissionResult(
                version,
                "",
                OUTCOME_REJECTED,
                "缺少架构：" + "、".join(missing) + "，无法发布",
            )
        return self.maybe_publish(version, retry=True)

    def reconcile(self) -> list[SubmissionResult]:
        """Publish the highest complete version that is ahead of the tag.

        Called by the background thread and after each state-changing request.
        Only the single best candidate is published, so the tag never flips
        through intermediate versions.  A failure or a slow verification for
        one version never stops a newer complete version from publishing.
        """

        results: list[SubmissionResult] = []
        try:
            state = self.store.read_state()
        except StoreError:
            return results
        versions = state.get("versions") or {}
        current = state.get("current") or {}
        current_version = current.get("version")
        candidates: list[str] = []
        for version, entry in versions.items():
            parsed = parse_version(version)
            if parsed is None:
                continue
            if entry.get("publishError"):
                # Leave failed publish attempts to explicit retries so an
                # operator can inspect them; newer versions still proceed.
                continue
            if not all(a in (entry.get("arches") or {}) for a in self.cfg.arches):
                continue
            if (
                current_version
                and compare_versions(version, current_version) <= 0
            ):
                continue
            candidates.append(version)
        if not candidates:
            return results
        candidates.sort(key=lambda v: parse_version(v).parts)  # type: ignore[union-attr]
        best = candidates[-1]
        try:
            results.append(self.maybe_publish(best))
        except Exception as exc:  # noqa: BLE001 - reconcile must not die
            log.exception("publishing %s failed", best)
            results.append(
                SubmissionResult(
                    best, "", OUTCOME_ACCEPTED, f"发布失败：{exc}"
                )
            )
        return results


def submit_paths(
    manager: ReleaseManager,
    items: list[tuple[Path, Classification, str]],
) -> list[SubmissionResult]:
    """Verify and ingest several artifacts, isolating failures per item."""

    try:
        return manager.submit_many(items)
    except Exception:  # noqa: BLE001 - fall back to per-item isolation
        log.exception("batch verification failed; retrying item by item")
    results: list[SubmissionResult] = []
    for directory, classification, origin_name in items:
        try:
            results.append(manager.submit(directory, classification, origin_name))
        except Exception as exc:  # noqa: BLE001 - one bad item must not abort
            log.exception("verifying %s failed", origin_name)
            version = classification.version
            results.append(
                SubmissionResult(
                    version=str(version) if version else "?",
                    arch=classification.arch or "?",
                    outcome=OUTCOME_REJECTED,
                    detail=f"核验异常：{exc}",
                )
            )
    return results
