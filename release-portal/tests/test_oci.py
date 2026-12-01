import json

import pytest

from app.oci import find_layout_root, verify_layout
from app.versions import classify_name, compare_versions, parse_version

from conftest import blob_path, make_layout


# -- version parsing ----------------------------------------------------------
@pytest.mark.parametrize(
    "raw,canonical,parts",
    [
        ("1.2.3", "1.2.3", (1, 2, 3)),
        ("v2.0", "2.0", (2, 0)),
        ("2026.11.30", "2026.11.30", (2026, 11, 30)),
        ("007", "7", (7,)),
    ],
)
def test_parse_version(raw, canonical, parts):
    parsed = parse_version(raw)
    assert parsed is not None
    assert parsed.text == canonical
    assert parsed.parts == parts


@pytest.mark.parametrize(
    "raw",
    ["", "1.2.3-rc1", "latest", "1..2", "1.2.3.4.5.6.7.8.9", "１.２", "1,2"],
)
def test_parse_version_rejects_non_numeric(raw):
    assert parse_version(raw) is None


def test_compare_versions_is_numeric():
    assert compare_versions("1.10.0", "1.9.0") > 0
    assert compare_versions("2", "2.0.0") == 0
    assert compare_versions("2.0.0", "2.0.1") < 0


# -- name classification ------------------------------------------------------
@pytest.mark.parametrize(
    "name,version,arch",
    [
        ("app-1.2.3-amd64", "1.2.3", "amd64"),
        ("myapp-2.0.0-arm64.tar", "2.0.0", "arm64"),
        ("myapp-2.0.0-arm64.tar.gz", "2.0.0", "arm64"),
        ("myapp_3.1.4_x86_64.tgz", "3.1.4", "amd64"),
        ("myapp-4.0.1-aarch64.zip", "4.0.1", "arm64"),
        ("service-2026.11-amd64.oci", "2026.11", "amd64"),
        ("amd64-7.7.7-service", "7.7.7", "amd64"),
        ("app-v5.0-arm64", "5.0", "arm64"),
    ],
)
def test_classify_name(name, version, arch):
    classification = classify_name(name)
    assert classification.version is not None
    assert classification.version.text == version
    assert classification.arch == arch


def test_classify_name_ignores_digits_inside_arch_token():
    # "64" in x86_64 must not be mistaken for the version.
    classification = classify_name("web-9.2-x86_64")
    assert classification.version is not None
    assert classification.version.text == "9.2"


@pytest.mark.parametrize(
    "name",
    ["app-amd64", "app-1.2.3", "app-1.2.3-amd64-arm64", "app-latest-amd64"],
)
def test_classify_name_rejects_incomplete(name):
    classification = classify_name(name)
    assert not classification.usable


# -- layout verification ------------------------------------------------------
def test_verify_good_layout(tmp_path):
    layout = make_layout(tmp_path / "app-1.0.0-amd64", "amd64", "1.0.0", layers=3)
    report = verify_layout(layout["root"], 10**9, 10**6)
    assert report.ok, report.errors
    assert report.arch == "amd64"
    assert report.manifest_digest == layout["manifest"]
    assert report.manifest_size == layout["manifest_size"]
    assert report.config_digest == layout["config"]
    # manifest + config + 3 layers
    assert len(report.objects) == 5
    assert {obj.status for obj in report.objects} == {"ok"}


def test_verify_reports_missing_layer(tmp_path):
    layout = make_layout(tmp_path / "app-1.0.0-amd64", "amd64", "1.0.0")
    blob_path(layout["root"], layout["layers"][0]).unlink()
    report = verify_layout(layout["root"], 10**9, 10**6)
    assert not report.ok
    missing = [obj for obj in report.objects if obj.status == "missing"]
    assert [obj.digest for obj in missing] == [layout["layers"][0]]
    assert any("缺失" in error for error in report.errors)


def test_verify_reports_corrupt_config(tmp_path):
    layout = make_layout(tmp_path / "app-1.0.0-amd64", "amd64", "1.0.0")
    target = blob_path(layout["root"], layout["config"])
    data = bytearray(target.read_bytes())
    data[-1] = data[-1] ^ 0xFF
    target.write_bytes(bytes(data))
    report = verify_layout(layout["root"], 10**9, 10**6)
    assert not report.ok
    corrupt = [obj for obj in report.objects if obj.status != "ok"]
    assert [obj.digest for obj in corrupt] == [layout["config"]]
    assert corrupt[0].status in {"digest_mismatch", "size_mismatch"}


def test_verify_reports_size_mismatch(tmp_path):
    layout = make_layout(tmp_path / "app-1.0.0-amd64", "amd64", "1.0.0")
    target = blob_path(layout["root"], layout["layers"][0])
    target.write_bytes(target.read_bytes() + b"extra")
    report = verify_layout(layout["root"], 10**9, 10**6)
    assert not report.ok
    statuses = {obj.digest: obj.status for obj in report.objects}
    assert statuses[layout["layers"][0]] == "size_mismatch"


def test_verify_rejects_duplicate_json_keys(tmp_path):
    layout = make_layout(tmp_path / "app-1.0.0-amd64", "amd64", "1.0.0")
    index_path = layout["root"] / "index.json"
    document = json.loads(index_path.read_text())
    raw = json.dumps(document)
    index_path.write_text(raw.replace('"schemaVersion": 2', '"schemaVersion": 2, "schemaVersion": 2', 1))
    report = verify_layout(layout["root"], 10**9, 10**6)
    assert not report.ok
    assert any("重复键" in error for error in report.errors)


def test_verify_arch_mismatch_between_manifest_and_config(tmp_path):
    layout = make_layout(
        tmp_path / "app-1.0.0-amd64",
        "amd64",
        "1.0.0",
        extra_manifest_platform="arm64",
    )
    report = verify_layout(layout["root"], 10**9, 10**6)
    assert not report.ok
    assert report.arch is None


def test_verify_rejects_unsupported_arch(tmp_path):
    layout = make_layout(tmp_path / "app-1.0.0-riscv", "riscv64", "1.0.0")
    report = verify_layout(layout["root"], 10**9, 10**6)
    assert not report.ok


def test_verify_max_blob_size(tmp_path):
    layout = make_layout(tmp_path / "app-1.0.0-amd64", "amd64", "1.0.0", layers=1)
    report = verify_layout(layout["root"], 10, 10**6)
    assert not report.ok


def test_find_layout_root_nested(tmp_path):
    make_layout(tmp_path / "bundle" / "app-1.0.0-amd64", "amd64", "1.0.0")
    root = find_layout_root(tmp_path / "bundle")
    assert (root / "index.json").is_file()
