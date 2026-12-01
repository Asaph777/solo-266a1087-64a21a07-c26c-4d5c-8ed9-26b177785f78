"""Uniform read access to an OCI layout, on disk or inside an uncompressed tar.

The verifier must apply exactly the same rules no matter how an operator
delivered the artifact.  Both delivery forms are therefore exposed through a
small read-only interface:

* :class:`DirectorySource` reads an already unpacked layout directory.
* :class:`TarSource` reads members of an *uncompressed* OCI tar in place, so a
  large image never has to be unpacked into a second complete copy on disk.

All bulk reads are chunked.  ``TarSource`` indexes the archive once (headers
only) and then serves member data with bounded positional reads, which also
lets it detect a truncated archive precisely.
"""

from __future__ import annotations

import hashlib
import os
import stat
import tarfile
from pathlib import Path
from typing import Iterator

CHUNK_SIZE = 1024 * 1024

# OCI archives (``oci-archive``) are plain tars; ``.oci`` is an accepted
# spelling for the same container.
UNCOMPRESSED_TAR_SUFFIXES = (".tar", ".oci")


class LayoutError(Exception):
    """No usable OCI layout can be read from the given location."""


class LayoutSource:
    """Read-only view of a layout using paths relative to the layout root."""

    root: Path

    # -- existence ---------------------------------------------------------
    def exists(self, relative: str) -> bool:
        raise NotImplementedError

    def is_file(self, relative: str) -> bool:
        raise NotImplementedError

    def file_size(self, relative: str) -> int | None:
        raise NotImplementedError

    # -- data --------------------------------------------------------------
    def iter_chunks(
        self, relative: str, chunk_size: int = CHUNK_SIZE
    ) -> Iterator[bytes]:
        raise NotImplementedError

    def hash(
        self, relative: str, algorithm: str, limit: int
    ) -> tuple[str, int]:
        """Stream ``relative`` through ``algorithm`` in bounded chunks."""

        hasher = hashlib.new(algorithm)
        total = 0
        for chunk in self.iter_chunks(relative):
            total += len(chunk)
            if total > limit:
                raise ValueError(f"blob 超过允许大小 {limit} 字节")
            hasher.update(chunk)
        return hasher.hexdigest(), total

    def read_bytes(self, relative: str, limit: int | None = None) -> bytes:
        size = self.file_size(relative)
        if size is None:
            raise FileNotFoundError(relative)
        if limit is not None and size > limit:
            raise ValueError(f"{relative} 超过允许大小 {limit} 字节")
        data = b"".join(self.iter_chunks(relative))
        if len(data) != size:
            raise OSError(f"{relative} 读取长度不符（预期 {size}，实际 {len(data)}）")
        return data


class DirectorySource(LayoutSource):
    """An already materialised OCI layout directory."""

    def __init__(self, root: Path):
        self.root = Path(root)

    def _path(self, relative: str) -> Path:
        return self.root / relative

    def exists(self, relative: str) -> bool:
        try:
            return self._path(relative).exists()
        except OSError:
            return False

    def is_file(self, relative: str) -> bool:
        try:
            return stat.S_ISREG(self._path(relative).stat().st_mode)
        except OSError:
            return False

    def file_size(self, relative: str) -> int | None:
        try:
            info = self._path(relative).stat()
        except OSError:
            return None
        return info.st_size if stat.S_ISREG(info.st_mode) else None

    def iter_chunks(
        self, relative: str, chunk_size: int = CHUNK_SIZE
    ) -> Iterator[bytes]:
        with self._path(relative).open("rb") as handle:
            while True:
                chunk = handle.read(chunk_size)
                if not chunk:
                    break
                yield chunk


def normalize_member_name(name: str) -> str:
    """Normalise a tar member name, rejecting anything unsafe.

    Uses the same rules as uploaded-archive extraction: no absolute paths, no
    backslashes and no ``..`` components.  A trailing slash (directory entry)
    and leading ``./`` are normalised away.
    """

    if not name or name.startswith("/") or "\\" in name or "\x00" in name:
        raise LayoutError(f"归档条目路径不安全：{name!r}")
    parts = [part for part in name.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise LayoutError(f"归档条目包含上级目录：{name!r}")
    return "/".join(parts)


class TarSource(LayoutSource):
    """An uncompressed OCI tar read in place (no extraction copy)."""

    def __init__(self, path: Path, max_bytes: int | None = None):
        self.root = Path(path)
        self._files: dict[str, tuple[int, int]] = {}
        self._dirs: set[str] = set()
        self._prefix = ""
        self._archive_size = 0
        self.error: str | None = None
        try:
            self._scan(max_bytes)
        except (LayoutError, OSError) as exc:
            self.error = str(exc)
        except tarfile.TarError as exc:  # pragma: no cover - defensive
            self.error = f"无法读取未压缩 tar 归档：{exc}"

    # -- indexing ----------------------------------------------------------
    def _scan(self, max_bytes: int | None) -> None:
        try:
            self._archive_size = self.root.stat().st_size
        except OSError as exc:
            raise LayoutError(f"无法读取归档 {self.root}：{exc}") from exc
        members: dict[str, tuple[int, int]] = {}
        dirs: set[str] = set()
        total = 0
        has_end_marker = False
        with tarfile.open(self.root, "r:") as archive:
            try:
                for member in archive:
                    name = normalize_member_name(member.name)
                    if not name:
                        continue
                    if member.issym() or member.islnk():
                        raise LayoutError(f"归档中不允许链接：{member.name!r}")
                    if member.isdir():
                        dirs.add(name)
                        continue
                    if not member.isfile():
                        raise LayoutError(
                            f"不支持的归档条目类型：{member.name!r}"
                        )
                    total += member.size
                    if max_bytes is not None and total > max_bytes:
                        raise LayoutError("归档内容超过允许大小，已中止")
                    if member.offset_data < 0 or (
                        member.offset_data + member.size > self._archive_size
                    ):
                        raise LayoutError(
                            f"归档截断：条目 {member.name!r} 的数据不完整"
                        )
                    # Duplicate entries are legal in tar and the later copy
                    # wins, matching what extracting the archive would yield.
                    members[name] = (member.offset_data, member.size)
            except (tarfile.TarError, EOFError, OSError) as exc:
                raise LayoutError(
                    f"归档截断或损坏（无法读取未压缩 tar）：{exc}"
                ) from exc
            # A clean end is either the end-of-archive zero blocks, or EOF
            # right after the last member (tars written to a pipe often omit
            # the trailer).  Anything else means the archive was cut short.
            has_end_marker = archive.offset >= self._archive_size or (
                self._is_zero_region(archive.offset)
            )
        if not has_end_marker:
            raise LayoutError("归档截断：缺少结束标记，可能有条目数据不完整")

        prefix = self._detect_prefix(members)
        self._prefix = prefix
        for name, location in members.items():
            relative = self._strip_prefix(name, prefix)
            if relative is None:
                # A file outside the layout root (e.g. a sibling README).
                continue
            self._files[relative] = location
        for name in dirs:
            relative = self._strip_prefix(name, prefix)
            if relative is not None:
                self._dirs.add(relative)

    def _is_zero_region(self, offset: int) -> bool:
        """Whether everything from ``offset`` to EOF is zero padding."""

        if offset >= self._archive_size:
            return True
        with self.root.open("rb") as handle:
            handle.seek(offset)
            while True:
                chunk = handle.read(CHUNK_SIZE)
                if not chunk:
                    return True
                if chunk.count(0) != len(chunk):
                    return False

    @staticmethod
    def _detect_prefix(members: dict[str, tuple[int, int]]) -> str:
        if "oci-layout" in members or "index.json" in members:
            # Verification reports a missing marker itself.
            return ""
        top_dirs = {name.split("/", 1)[0] for name in members if "/" in name}
        matches = sorted(
            d
            for d in top_dirs
            if f"{d}/oci-layout" in members or f"{d}/index.json" in members
        )
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise LayoutError("归档包含多个 OCI 布局目录，无法确定使用哪一个")
        raise LayoutError("未找到 OCI 布局（缺少 oci-layout 标记或 index.json）")

    @staticmethod
    def _strip_prefix(name: str, prefix: str) -> str | None:
        if not prefix:
            return name
        if name == prefix:
            return None
        start = prefix + "/"
        if not name.startswith(start):
            return None
        return name[len(start) :]

    # -- reads -------------------------------------------------------------
    def exists(self, relative: str) -> bool:
        if relative in self._files or relative in self._dirs:
            return True
        prefix = relative.rstrip("/") + "/"
        return any(name.startswith(prefix) for name in self._files)

    def is_file(self, relative: str) -> bool:
        return relative in self._files

    def file_size(self, relative: str) -> int | None:
        location = self._files.get(relative)
        return None if location is None else location[1]

    def iter_chunks(
        self, relative: str, chunk_size: int = CHUNK_SIZE
    ) -> Iterator[bytes]:
        location = self._files.get(relative)
        if location is None:
            raise FileNotFoundError(relative)
        offset, size = location
        remaining = size
        position = offset
        fd = os.open(self.root, os.O_RDONLY)
        try:
            while remaining:
                want = min(chunk_size, remaining)
                chunk = os.pread(fd, want, position)
                if not chunk:
                    raise OSError(
                        f"归档截断：{relative} 的数据不完整"
                        f"（还缺 {remaining} 字节）"
                    )
                remaining -= len(chunk)
                position += len(chunk)
                yield chunk
        finally:
            os.close(fd)


def is_uncompressed_tar(name: str) -> bool:
    return name.lower().endswith(UNCOMPRESSED_TAR_SUFFIXES)


def source_for_path(path: Path, max_bytes: int | None = None) -> LayoutSource:
    """Pick the read strategy for a server-side artifact path."""

    candidate = Path(path)
    if candidate.is_dir():
        return DirectorySource(candidate)
    if is_uncompressed_tar(candidate.name):
        return TarSource(candidate, max_bytes)
    raise LayoutError("仅支持 OCI 布局目录或未压缩的 .tar 归档")
