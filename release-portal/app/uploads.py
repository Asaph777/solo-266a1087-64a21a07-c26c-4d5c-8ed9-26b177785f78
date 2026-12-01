"""Safe extraction of uploaded archives into a scratch directory.

Uploads are untrusted: entries may not be absolute, may not escape the target
directory, and the total extracted size is bounded.  Symbolic and hard links
are refused outright so a link cannot smuggle in content from outside.
"""

from __future__ import annotations

import os
import shutil
import stat
import tarfile
import zipfile
from pathlib import Path

from .config import Config


class UploadError(Exception):
    """The upload cannot be turned into a readable directory."""


def _check_member_path(name: str) -> Path:
    if not name or name.startswith("/") or "\\" in name:
        raise UploadError(f"归档条目路径不安全：{name!r}")
    member = Path(name)
    if any(part == ".." for part in member.parts):
        raise UploadError(f"归档条目包含上级目录：{name!r}")
    if member.is_absolute():
        raise UploadError(f"归档条目使用绝对路径：{name!r}")
    return member


def _inside(target_root: Path, candidate: Path) -> bool:
    try:
        candidate.relative_to(target_root)
    except ValueError:
        return False
    return True


def _extract_tar(archive: Path, target: Path, cfg: Config) -> None:
    try:
        handle = tarfile.open(archive, "r:*")
    except (tarfile.TarError, OSError) as exc:
        raise UploadError(f"无法读取 tar 归档：{exc}") from exc
    root = target.resolve()
    total = 0
    with handle:
        for member in handle:
            member_path = _check_member_path(member.name)
            destination = (root / member_path).resolve()
            if not _inside(root, destination):
                raise UploadError(f"归档条目越界：{member.name!r}")
            if member.issym() or member.islnk():
                raise UploadError(f"归档中不允许链接：{member.name!r}")
            if member.isdir():
                destination.mkdir(parents=True, exist_ok=True)
                continue
            if not member.isfile():
                raise UploadError(f"不支持的归档条目类型：{member.name!r}")
            total += member.size
            if total > cfg.max_uncompressed_bytes:
                raise UploadError("解压后超过允许大小，已中止")
            destination.parent.mkdir(parents=True, exist_ok=True)
            extracted = handle.extractfile(member)
            if extracted is None:
                continue
            with extracted, destination.open("wb") as out:
                shutil.copyfileobj(extracted, out, length=1024 * 1024)


def _extract_zip(archive: Path, target: Path, cfg: Config) -> None:
    total = 0
    try:
        handle = zipfile.ZipFile(archive)
    except (zipfile.BadZipFile, OSError) as exc:
        raise UploadError(f"无法读取 zip 归档：{exc}") from exc
    root = target.resolve()
    with handle:
        for info in handle.infolist():
            member_path = _check_member_path(info.filename)
            destination = (root / member_path).resolve()
            if not _inside(root, destination):
                raise UploadError(f"归档条目越界：{info.filename!r}")
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                raise UploadError(f"zip 中不允许符号链接：{info.filename!r}")
            if info.is_dir():
                destination.mkdir(parents=True, exist_ok=True)
                continue
            total += info.file_size
            if total > cfg.max_uncompressed_bytes:
                raise UploadError("解压后超过允许大小，已中止")
            destination.parent.mkdir(parents=True, exist_ok=True)
            with handle.open(info) as src, destination.open("wb") as out:
                shutil.copyfileobj(src, out, length=1024 * 1024)


def _copy_tree(source: Path, target: Path, cfg: Config) -> None:
    """Copy a server-side directory (used for directory picks and staging)."""

    total = 0
    root = source.resolve()
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for name in filenames:
            src = Path(dirpath) / name
            if src.is_symlink() or not src.is_file():
                continue
            relative = src.relative_to(root)
            destination = target / relative
            total += src.stat().st_size
            if total > cfg.max_extracted_bytes:
                raise UploadError("上传内容总大小超过限制")
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, destination)


def extract_upload(
    source: Path, target: Path, filename: str, cfg: Config
) -> None:
    """Materialise ``source`` under ``target`` (which must be empty)."""

    target.mkdir(parents=True, exist_ok=True)
    lowered = filename.lower()
    if source.is_dir():
        _copy_tree(source, target, cfg)
        return
    if lowered.endswith((".tar", ".tar.gz", ".tgz", ".tar.xz", ".txz", ".tar.bz2")):
        _extract_tar(source, target, cfg)
        return
    if lowered.endswith(".zip"):
        _extract_zip(source, target, cfg)
        return
    raise UploadError("仅支持 OCI 布局目录或包含布局的 tar/zip 归档")

