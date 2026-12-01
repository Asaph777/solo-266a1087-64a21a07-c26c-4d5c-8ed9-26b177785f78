"""Flask application for the local OCI release portal."""

from __future__ import annotations

import io
import json
import logging
import tarfile
import tempfile
import threading
from pathlib import Path
from typing import Any

from flask import (
    Flask,
    Response,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)

from .config import Config, load_config
from .layout import is_uncompressed_tar
from .oci import (
    INDEX_MEDIA_TYPE,
    MANIFEST_MEDIA_TYPE,
    blob_file,
    load_json_bytes,
    parse_digest,
)
from .release import (
    OUTCOME_DUPLICATE,
    OUTCOME_REJECTED,
    ReleaseManager,
    submit_paths,
)
from .store import Store, StoreError
from .uploads import UploadError, extract_upload
from .util import json_bytes
from .versions import classify_name, parse_version

log = logging.getLogger(__name__)

LOCAL_ARTIFACT_SUFFIXES = (
    ".tar",
    ".tar.gz",
    ".tgz",
    ".tar.xz",
    ".txz",
    ".tar.bz2",
    ".zip",
    ".oci",
)
LOCAL_ARTIFACT_MARKERS = {"index.json", "oci-layout"}


class UnusableArtifact(Exception):
    """A selected local path cannot be used as an artifact."""


# -- background reconciler ----------------------------------------------------
class Reconciler(threading.Thread):
    """Publishes complete versions that are behind the tag.

    Runs independently of request handling so a slow or broken verification
    for one version cannot hold up publication of another complete version.
    """

    def __init__(self, app: Flask, interval: float):
        super().__init__(name="reconciler", daemon=True)
        self.app = app
        self.interval = max(interval, 0.5)
        self.stop_event = threading.Event()

    def run(self) -> None:
        while not self.stop_event.wait(self.interval):
            try:
                with self.app.app_context():
                    manager = self.app.extensions["release_manager"]
                    manager.reconcile()
            except Exception:  # noqa: BLE001 - keep the loop alive
                log.exception("reconciler iteration failed")

    def stop(self) -> None:
        self.stop_event.set()


def create_app(config: dict[str, Any] | None = None) -> Flask:
    cfg: Config = load_config(config)
    app = Flask(__name__)
    app.config["PORTAL_CONFIG"] = cfg
    app.secret_key = cfg.secret_key
    app.config["MAX_CONTENT_LENGTH"] = cfg.max_upload_bytes

    store = Store(cfg)
    store.initialise()
    manager = ReleaseManager(cfg, store)
    app.extensions["store"] = store
    app.extensions["release_manager"] = manager

    @app.context_processor
    def inject_globals() -> dict[str, Any]:
        return {"config": cfg, "arches": cfg.arches, "tag": cfg.tag}

    # -- pages -------------------------------------------------------------
    @app.get("/healthz")
    def healthz() -> Response:
        try:
            store.read_state()
        except StoreError as exc:
            return jsonify({"status": "error", "detail": str(exc)}), 500
        return jsonify({"status": "ok", "tag": cfg.tag})

    @app.get("/")
    def index() -> str:
        try:
            state = store.read_state()
            versions = store.version_view(state)
            current = state.get("current")
            error = None
        except StoreError as exc:
            versions, current, error = [], None, str(exc)
        return render_template(
            "index.html",
            versions=versions,
            current=current,
            error=error,
            local_artifacts=list_local_artifacts(cfg),
        )

    @app.get("/versions/<version>")
    def version_detail(version: str) -> str:
        if parse_version(version) is None:
            abort(404)
        try:
            state = store.read_state()
        except StoreError as exc:
            abort(500, description=str(exc))
        entry = (state.get("versions") or {}).get(version)
        if not entry:
            abort(404)
        view = next(
            (row for row in store.version_view(state) if row["version"] == version),
            None,
        )
        attempts = store.attempts_for(version)
        return render_template(
            "version.html",
            version=version,
            entry=entry,
            view=view,
            attempts=attempts,
            current=state.get("current"),
        )

    @app.post("/publish/retry/<version>")
    def retry_publish(version: str) -> Response:
        if parse_version(version) is None:
            abort(404)
        result = manager.retry_publish(version)
        if result.publish_error:
            flash(f"{version} 发布失败，现行标签保持不变：{result.publish_error}", "error")
        elif result.published:
            flash(f"{version} 已发布到标签 {cfg.tag}", "success")
        else:
            flash(f"{version}：{result.detail}", "info")
        return redirect(url_for("version_detail", version=version))

    def stage_archive(path: Path, name: str, work: Path) -> Path | None:
        """Extract a server-side archive into ``work`` (nothing escapes the
        allowed artifact roots because ``path`` was already resolved)."""

        target = work / "extract"
        try:
            extract_upload(path, target, name, cfg)
        except UploadError as exc:
            flash(f"{name}：{exc}", "error")
            return None
        return target

    @app.post("/submit")
    def submit() -> Response:
        uploads = [f for f in request.files.getlist("artifact") if f and f.filename]
        picks = [p for p in request.form.getlist("local_path") if p.strip()]
        if not uploads and not picks:
            flash("请选择至少一个产物（本地产物或上传文件）", "error")
            return redirect(url_for("index"))
        jobs: list[tuple[Path, Any, str]] = []
        cleanup: list[Path] = []
        try:
            for storage in uploads:
                name = Path(storage.filename or "upload").name
                if is_uncompressed_tar(name):
                    # Keep the uncompressed tar as-is: it is read in place and
                    # only the verified blobs are retained, so no full second
                    # unpacked copy is written.  The name is preserved so the
                    # in-place reader recognises the tar format.
                    work = store.new_work_dir()
                    cleanup.append(work)
                    archive = work / f"upload{Path(name).suffix.lower()}"
                    storage.save(archive)
                    jobs.append((archive, classify_name(name), name))
                    continue
                work = store.new_work_dir()
                cleanup.append(work)
                name = Path(storage.filename or "upload").name
                archive = work / "upload.bin"
                storage.save(archive)
                target = stage_archive(archive, name, work)
                if target is not None:
                    jobs.append((target, classify_name(name), name))
            for pick in picks:
                try:
                    path = resolve_local_artifact(cfg, pick)
                except UnusableArtifact as exc:
                    flash(f"本地产物不可用：{exc}", "error")
                    continue
                if path is None:
                    flash(f"本地产物不可用或不在允许目录内：{pick}", "error")
                    continue
                # Directory names are classified before any copy happens.
                name = path.name
                if path.is_dir():
                    jobs.append((path, classify_name(name), f"{pick}（{name}）"))
                    continue
                if is_uncompressed_tar(name):
                    # Verify and ingest straight from the operator's tar.
                    jobs.append((path, classify_name(name), f"{pick}（{name}）"))
                    continue
                work = store.new_work_dir()
                cleanup.append(work)
                target = stage_archive(path, name, work)
                if target is not None:
                    jobs.append((target, classify_name(name), f"{pick}（{name}）"))
            if jobs:
                results = submit_paths(manager, jobs)
                # Reconcile other complete versions as well: a slow/failed item
                # above must not stop releases that are already complete.
                manager.reconcile()
                for (_, _, name), result in zip(jobs, results):
                    flash_result(result, name)
        finally:
            for path in cleanup:
                store.cleanup_work_dir(path)
        return redirect(url_for("index"))

    @app.post("/submit/json")
    def submit_json() -> Response:
        """Machine-facing submission used by CI scripts."""

        payload = request.get_json(silent=True) or {}
        picks = payload.get("paths") or []
        if not isinstance(picks, list) or not picks:
            return jsonify({"error": "paths 必须是非空数组"}), 400
        jobs = []
        cleanup: list[Path] = []
        try:
            for pick in picks:
                if not isinstance(pick, str):
                    return jsonify({"error": "paths 元素必须是字符串"}), 400
                try:
                    path = resolve_local_artifact(cfg, pick)
                except UnusableArtifact as exc:
                    return jsonify({"error": f"本地产物不可用：{exc}"}), 400
                if path is None:
                    return jsonify({"error": f"本地产物不可用：{pick}"}), 400
                if path.is_dir() or is_uncompressed_tar(path.name):
                    # Directories and uncompressed tars are read in place.
                    jobs.append((path, classify_name(path.name), pick))
                    continue
                work = store.new_work_dir()
                cleanup.append(work)
                target = stage_archive(path, path.name, work)
                if target is None:
                    return jsonify({"error": f"本地产物无法解压：{pick}"}), 400
                jobs.append((target, classify_name(path.name), pick))
            results = submit_paths(manager, jobs)
        finally:
            for path in cleanup:
                store.cleanup_work_dir(path)
        manager.reconcile()
        return jsonify({"results": [r.to_dict() for r in results]})

    # -- downloads ---------------------------------------------------------
    @app.get("/tags/<tag>/index.json")
    def download_tag_index(tag: str) -> Response:
        if tag != cfg.tag:
            abort(404)
        try:
            state = store.read_state()
        except StoreError:
            abort(404)
        current = state.get("current")
        if not current:
            abort(404, description="标签尚未发布")
        digest = current.get("indexDigest")
        try:
            path = store.root / "blobs" / "sha256" / digest.split(":", 1)[1]
        except (AttributeError, IndexError):
            abort(500)
        if not path.is_file():
            abort(404, description="索引对象缺失")
        return send_file(
            path,
            mimetype="application/vnd.oci.image.index.v1+json",
            as_attachment=True,
            download_name=f"{cfg.tag}-index.json",
            etag=digest,
            last_modified=path.stat().st_mtime,
        )

    @app.get("/exports/current.oci")
    def download_bundle() -> Response:
        """Stream a tar of the currently published layout (offline import).

        The tar is spooled to disk beyond a small in-memory threshold so a
        multi-gigabyte image does not have to fit in RAM.
        """

        try:
            state = store.read_state()
        except StoreError:
            abort(404)
        current = state.get("current") or {}
        document, index_digest = store.current_index_document() or (None, None)
        if not document or not index_digest:
            abort(404, description="当前没有已发布的标签")
        spool = tempfile.SpooledTemporaryFile(max_size=32 * 1024 * 1024)
        try:
            with tarfile.open(fileobj=spool, mode="w") as archive:
                index_bytes = json_bytes(document)
                _add_bytes(archive, "index.json", index_bytes)
                _add_bytes(
                    archive,
                    "oci-layout",
                    json.dumps({"imageLayoutVersion": "1.0.0"}).encode(),
                )
                for digest in _walk_digests(document, store):
                    blob = store.root / "blobs" / "sha256" / digest.split(":", 1)[1]
                    if blob.is_file():
                        archive.add(
                            str(blob),
                            arcname=f"blobs/sha256/{digest.split(':', 1)[1]}",
                            recursive=False,
                        )
            size = spool.tell()
            spool.seek(0)

            def chunks():
                try:
                    while True:
                        chunk = spool.read(1024 * 1024)
                        if not chunk:
                            break
                        yield chunk
                finally:
                    spool.close()

            response = Response(chunks(), mimetype="application/x-tar")
        except BaseException:
            spool.close()
            raise
        response.headers["Content-Length"] = str(size)
        response.headers["Content-Disposition"] = (
            "attachment; filename="
            f'"{cfg.tag}-{current.get("version", "current")}.oci.tar"'
        )
        return response

    # -- errors ------------------------------------------------------------
    @app.errorhandler(404)
    def not_found(exc: Any) -> Response:
        return render_template("error.html", code=404, message=getattr(exc, "description", "未找到")), 404

    @app.errorhandler(413)
    def too_large(exc: Any) -> Response:
        return render_template("error.html", code=413, message="上传内容超过大小限制"), 413

    @app.errorhandler(500)
    def server_error(exc: Any) -> Response:
        return render_template("error.html", code=500, message=getattr(exc, "description", "服务器错误")), 500

    # -- background thread -------------------------------------------------
    if cfg.start_reconciler and not app.testing:
        reconciler = Reconciler(app, cfg.reconcile_interval)
        reconciler.start()
        app.extensions["reconciler"] = reconciler
    return app


# -- helpers ------------------------------------------------------------------
def _add_bytes(archive: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mode = 0o644
    archive.addfile(info, io.BytesIO(data))


def _walk_digests(document: Any, store: Store) -> list[str]:
    """All blobs needed to resolve ``document`` offline (deepest-first)."""

    found: list[str] = []

    def visit(current: Any) -> None:
        if not isinstance(current, dict):
            return
        for descriptor in current.get("manifests") or []:
            if not isinstance(descriptor, dict):
                continue
            digest = descriptor.get("digest")
            if not isinstance(digest, str) or parse_digest(digest) is None:
                continue
            if descriptor.get("mediaType") in (INDEX_MEDIA_TYPE, MANIFEST_MEDIA_TYPE):
                try:
                    child = load_json_bytes(blob_file(store.root, digest).read_bytes())
                except (OSError, ValueError):
                    child = None
                if isinstance(child, dict):
                    if descriptor.get("mediaType") == INDEX_MEDIA_TYPE:
                        visit(child)
                    else:
                        # Manifest: pull in config + layers, then the manifest.
                        for key in ("config",):
                            child_descriptor = child.get(key)
                            if (
                                isinstance(child_descriptor, dict)
                                and isinstance(child_descriptor.get("digest"), str)
                            ):
                                found.append(child_descriptor["digest"])
                        for layer in child.get("layers") or []:
                            if isinstance(layer, dict) and isinstance(
                                layer.get("digest"), str
                            ):
                                found.append(layer["digest"])
            if digest not in found:
                found.append(digest)

    visit(document)
    # De-duplicate while keeping deterministic order.
    return list(dict.fromkeys(found))


def flash_result(result: Any, name: str) -> None:
    if result.outcome == OUTCOME_REJECTED:
        if result.detail and result.detail.startswith("写入对象库失败"):
            flash(f"{name}：入库写入失败 —— {result.detail}", "error")
        else:
            flash(f"{name}：核验未通过 —— {result.detail}", "error")
        return
    if result.outcome == OUTCOME_DUPLICATE:
        flash(f"{name}：{result.detail}", "warning")
        return
    if result.publish_error:
        flash(f"{name}：{result.detail}", "error")
        return
    if result.published:
        flash(f"{name}：核验通过，已发布 {result.version}", "success")
        return
    flash(f"{name}：核验通过并已入库（{result.detail}）", "info")


def resolve_local_artifact(cfg: Config, pick: str) -> Path | None:
    """Resolve a server-side path, refusing anything outside the roots.

    ``FileNotFoundError`` from ``resolve`` means the candidate does not exist;
    other ``OSError`` values (for example ``ENOTDIR`` when a parent is a file)
    are surfaced so the page can explain why the pick was unusable.
    """

    candidate = Path(pick)
    if not candidate.is_absolute():
        candidate = cfg.artifact_dir / candidate
    try:
        resolved = candidate.resolve(strict=False)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise UnusableArtifact(f"无法解析本地产物路径：{exc}") from exc
    allowed_roots = []
    for root in (cfg.artifact_dir, cfg.data_dir / "incoming"):
        try:
            allowed_roots.append(root.resolve())
        except OSError:
            continue
    if not any(
        resolved == root or root in resolved.parents for root in allowed_roots
    ):
        return None
    if not resolved.exists():
        return None
    return resolved


def list_local_artifacts(cfg: Config) -> list[dict[str, Any]]:
    """Enumerate local artifacts with their parsed version/architecture.

    A local artifact is either a directory/tar/zip containing an OCI layout, or
    a bare layout directory (``index.json`` present).
    """

    entries: list[dict[str, Any]] = []
    roots = [cfg.artifact_dir, cfg.data_dir / "incoming"]
    seen: set[str] = set()
    for root in roots:
        if not root.is_dir():
            continue
        try:
            children = sorted(root.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for child in children:
            if child.name.startswith("."):
                continue
            key = str(child.resolve())
            if key in seen:
                continue
            seen.add(key)
            is_dir = child.is_dir()
            is_archive = child.is_file() and child.name.lower().endswith(
                LOCAL_ARTIFACT_SUFFIXES
            )
            looks_like_layout = is_dir and (
                (child / "index.json").is_file() or (child / "oci-layout").is_file()
            )
            if not (is_archive or looks_like_layout):
                continue
            classification = classify_name(child.name)
            entries.append(
                {
                    "name": child.name,
                    "path": str(child),
                    "kind": "directory" if is_dir else "archive",
                    "version": str(classification.version)
                    if classification.version
                    else None,
                    "arch": classification.arch,
                    "reason": classification.reason,
                    "usable": classification.usable,
                }
            )
    entries.sort(
        key=lambda item: (
            parse_version(item["version"]).parts
            if item["version"] and parse_version(item["version"])
            else (),
            item["name"],
        ),
        reverse=True,
    )
    return entries


def main() -> None:  # pragma: no cover - entrypoint
    logging.basicConfig(level=logging.INFO)
    cfg = load_config()
    app = create_app({})
    app.run(host=cfg.host, port=cfg.port, debug=cfg.debug, threaded=True)
