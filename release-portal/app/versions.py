"""Numeric release versions and artifact-name classification."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable

from .config import normalize_arch

_VERSION_RE = re.compile(r"^[0-9]+(?:\.[0-9]+){0,7}$")
_VERSION_TOKEN_RE = re.compile(
    r"(?<![0-9A-Za-z])(?:[vV])?[0-9]+(?:\.[0-9]+)*(?![0-9A-Za-z])"
)

_ARCH_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9])(amd64|x86_64|x86-64|arm64|aarch64)(?![A-Za-z0-9])",
    re.IGNORECASE,
)

ARCHIVE_SUFFIXES = (
    ".tar.gz",
    ".tar.xz",
    ".tar.bz2",
    ".tgz",
    ".txz",
    ".tbz2",
    ".tar",
    ".oci",
)


@dataclass(frozen=True)
class Version:
    """A numeric version such as ``1.2.3`` or ``2026.11``."""

    text: str
    parts: tuple[int, ...]

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.text


def parse_version(raw: object) -> Version | None:
    """Parse a numeric version, ignoring a single leading ``v``.

    ``None`` is returned for anything that is not purely numeric (for example
    ``1.2.3-rc1``), because the portal only accepts numeric release numbers.
    """

    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if text[:1] in {"v", "V"}:
        text = text[1:]
    if not _VERSION_RE.match(text):
        return None
    parts = tuple(int(piece) for piece in text.split("."))
    if any(part > 2**63 - 1 for part in parts):
        return None
    canonical = ".".join(str(part) for part in parts)
    return Version(canonical, parts)


def compare_versions(left: Version | str, right: Version | str) -> int:
    """Compare two versions numerically, padding missing components with 0."""

    a = left if isinstance(left, Version) else parse_version(left)
    b = right if isinstance(right, Version) else parse_version(right)
    if a is None or b is None:
        raise ValueError("compare_versions requires numeric versions")
    size = max(len(a.parts), len(b.parts))
    pa = a.parts + (0,) * (size - len(a.parts))
    pb = b.parts + (0,) * (size - len(b.parts))
    return (pa > pb) - (pa < pb)


def version_key(version: Version) -> str:
    return version.text


def strip_archive_suffix(name: str) -> str:
    lower = name.lower()
    for suffix in ARCHIVE_SUFFIXES:
        if lower.endswith(suffix) and len(name) > len(suffix):
            return name[: -len(suffix)]
    return name


@dataclass(frozen=True)
class Classification:
    """Result of reading version and architecture out of an artifact name."""

    version: Version | None
    arch: str | None
    reason: str | None = None

    @property
    def usable(self) -> bool:
        return self.version is not None and self.arch is not None


def _select_version_token(
    text: str, candidates: list[tuple[int, int, Version]], arch_span: tuple[int, int] | None
) -> Version | None:
    if not candidates:
        return None
    if arch_span is not None:
        start, end = arch_span
        before = [c for c in candidates if c[1] <= start]
        after = [c for c in candidates if c[0] >= end]
        if before:
            return max(before, key=lambda item: item[1])[2]
        if after:
            return min(after, key=lambda item: item[0])[2]
        # Only candidates overlapping the architecture token are left, e.g.
        # the "64" inside "x86-64"; those cannot be the version.
        return None
    return candidates[-1][2]


def classify_name(name: str) -> Classification:
    """Classify a filename or directory name.

    The documented convention is ``<product>-<version>-<arch>[.tar|.oci...]``;
    the version token nearest to the architecture token is used.
    """

    stem = strip_archive_suffix(name)

    arch_matches = list(_ARCH_TOKEN_RE.finditer(stem))
    if not arch_matches:
        return Classification(None, None, "文件名中没有可识别的架构（amd64/arm64）")
    arches = {normalize_arch(match.group(1)) for match in arch_matches}
    if len(arches) > 1:
        return Classification(None, None, "文件名中同时出现了多个架构")
    arch = arches.pop()
    assert arch is not None
    # Use the first architecture occurrence to anchor the version token.
    anchor = arch_matches[0]
    arch_span = (anchor.start(), anchor.end())

    candidates: list[tuple[int, int, Version]] = []
    for match in _VERSION_TOKEN_RE.finditer(stem):
        parsed = parse_version(match.group(0))
        if parsed is not None:
            candidates.append((match.start(), match.end(), parsed))

    if not candidates:
        return Classification(None, arch, "文件名中没有数字版号")
    version = _select_version_token(stem, candidates, arch_span)
    if version is None:
        return Classification(None, arch, "无法从文件名确定数字版号")
    return Classification(version, arch, None)


def find_arch_tokens(text: str) -> Iterable[str]:
    """Yield canonical architectures mentioned in ``text`` (helpers/tests)."""

    for match in _ARCH_TOKEN_RE.finditer(text):
        arch = normalize_arch(match.group(1))
        if arch:
            yield arch
