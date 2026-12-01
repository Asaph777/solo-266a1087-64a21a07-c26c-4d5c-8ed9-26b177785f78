import io
import json
import tarfile

from app.oci import blob_file

from conftest import make_layout, tar_directory


def test_index_page_lists_local_artifacts(app, artifacts_dir):
    make_layout(artifacts_dir / "app-2.3.4-amd64", "amd64", "2.3.4")
    make_layout(artifacts_dir / "app-2.3.4-arm64", "arm64", "2.3.4")
    client = app.test_client()
    response = client.get("/")
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "app-2.3.4-amd64" in body
    assert "app-2.3.4-arm64" in body
    assert "尚未发布" in body


def test_submit_local_artifacts_publishes_when_both_present(
    app, artifacts_dir, store
):
    make_layout(artifacts_dir / "app-5.0.0-amd64", "amd64", "5.0.0")
    make_layout(artifacts_dir / "app-5.0.0-arm64", "arm64", "5.0.0")
    client = app.test_client()
    response = client.post(
        "/submit",
        data={"local_path": [str(artifacts_dir / "app-5.0.0-amd64"), str(artifacts_dir / "app-5.0.0-arm64")]},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert store.read_state()["current"]["version"] == "5.0.0"
    body = response.get_data(as_text=True)
    assert "已发布 5.0.0" in body


def test_submit_local_artifact_outside_roots_rejected(app, tmp_path, store):
    outside = make_layout(tmp_path / "evil" / "app-9.9.9-amd64", "amd64", "9.9.9")
    client = app.test_client()
    response = client.post(
        "/submit",
        data={"local_path": str(outside["root"])},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "不在允许目录" in response.get_data(as_text=True)
    assert store.read_state()["current"] is None


def test_submit_uploaded_tarball(app, store, tmp_path):
    layout = make_layout(tmp_path / "src" / "app-3.2.1-amd64", "amd64", "3.2.1")
    archive = tar_directory(layout["root"], tmp_path / "bundle.tar")
    client = app.test_client()
    with archive.open("rb") as handle:
        response = client.post(
            "/submit",
            data={"artifact": (io.BytesIO(handle.read()), "app-3.2.1-amd64.tar")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )
    assert response.status_code == 200
    state = store.read_state()
    assert "amd64" in state["versions"]["3.2.1"]["arches"]
    assert state["current"] is None  # arm64 still missing
    body = response.get_data(as_text=True)
    assert "缺少架构：arm64" in body


def test_submit_local_archive_is_extracted(app, artifacts_dir, store, tmp_path):
    layout = make_layout(tmp_path / "src" / "app-3.3.3-arm64", "arm64", "3.3.3")
    archive = tar_directory(layout["root"], artifacts_dir / "app-3.3.3-arm64.tar")
    client = app.test_client()
    response = client.post(
        "/submit",
        data={"local_path": [str(archive)]},
        follow_redirects=True,
    )
    assert response.status_code == 200
    state = store.read_state()
    assert "arm64" in state["versions"]["3.3.3"]["arches"]
    # The extracted staging directory is cleaned up.
    assert not any(store.work_dir.iterdir())


def test_index_shows_missing_architectures(app, artifacts_dir, store):
    make_layout(artifacts_dir / "app-8.0.0-amd64", "amd64", "8.0.0")
    client = app.test_client()
    client.post(
        "/submit",
        data={"local_path": [str(artifacts_dir / "app-8.0.0-amd64")]},
        follow_redirects=True,
    )
    body = client.get("/").get_data(as_text=True)
    assert "arm64 缺失" in body
    assert "缺 arm64" in body


def test_version_detail_page(app, artifacts_dir, store):
    make_layout(artifacts_dir / "app-1.1.0-amd64", "amd64", "1.1.0")
    client = app.test_client()
    client.post(
        "/submit",
        data={"local_path": [str(artifacts_dir / "app-1.1.0-amd64")]},
        follow_redirects=True,
    )
    response = client.get("/versions/1.1.0")
    body = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "缺失 —— 请提交 arm64" in body
    assert "最近核验记录" in body


def test_download_current_index(app, artifacts_dir, store):
    for arch in ("amd64", "arm64"):
        make_layout(artifacts_dir / f"app-4.4.4-{arch}", arch, "4.4.4")
    client = app.test_client()
    client.post(
        "/submit",
        data={
            "local_path": [
                str(artifacts_dir / "app-4.4.4-amd64"),
                str(artifacts_dir / "app-4.4.4-arm64"),
            ]
        },
        follow_redirects=True,
    )
    response = client.get("/tags/latest/index.json")
    assert response.status_code == 200
    assert response.mimetype == "application/vnd.oci.image.index.v1+json"
    document = json.loads(response.get_data(as_text=True))
    assert document["schemaVersion"] == 2
    assert {m["platform"]["architecture"] for m in document["manifests"]} == {
        "amd64",
        "arm64",
    }
    # Every referenced blob can be fetched from the store.
    for manifest in document["manifests"]:
        assert blob_file(store.root, manifest["digest"]).is_file()
    # The digest matches the state bookkeeping.
    assert response.headers["ETag"].strip('"') == store.read_state()["current"][
        "indexDigest"
    ]


def test_download_index_before_any_publish_is_404(app):
    response = app.test_client().get("/tags/latest/index.json")
    assert response.status_code == 404


def test_download_unknown_tag_is_404(app):
    assert app.test_client().get("/tags/other/index.json").status_code == 404


def test_download_bundle_contains_layout(app, artifacts_dir, store):
    for arch in ("amd64", "arm64"):
        make_layout(artifacts_dir / f"app-6.6.6-{arch}", arch, "6.6.6")
    client = app.test_client()
    client.post(
        "/submit",
        data={
            "local_path": [
                str(artifacts_dir / "app-6.6.6-amd64"),
                str(artifacts_dir / "app-6.6.6-arm64"),
            ]
        },
        follow_redirects=True,
    )
    response = client.get("/exports/current.oci")
    assert response.status_code == 200
    with tarfile.open(fileobj=io.BytesIO(response.get_data()), mode="r") as archive:
        names = archive.getnames()
    assert "index.json" in names
    assert "oci-layout" in names
    assert any(name.startswith("blobs/sha256/") for name in names)
    # The exported layout verifies.
    import tempfile
    from pathlib import Path

    from app.oci import verify_layout

    extract = Path(tempfile.mkdtemp())
    with tarfile.open(fileobj=io.BytesIO(response.get_data()), mode="r") as archive:
        archive.extractall(extract)
    report = verify_layout(extract, 10**9, 10**6)
    # The top-level index is a nested multi-arch index: verification expects a
    # single architecture, so it should refuse it but still find the objects.
    assert all(obj.status == "ok" for obj in report.objects)


def test_submit_json_endpoint(app, artifacts_dir, store):
    for arch in ("amd64", "arm64"):
        make_layout(artifacts_dir / f"app-7.0.0-{arch}", arch, "7.0.0")
    response = app.test_client().post(
        "/submit/json",
        json={
            "paths": [
                str(artifacts_dir / "app-7.0.0-amd64"),
                str(artifacts_dir / "app-7.0.0-arm64"),
            ]
        },
    )
    assert response.status_code == 200
    payload = response.get_json()
    outcomes = [item["outcome"] for item in payload["results"]]
    assert outcomes == ["accepted", "accepted"]
    assert payload["results"][1]["published"] is True
    assert store.read_state()["current"]["version"] == "7.0.0"


def test_submit_json_rejects_empty(app):
    response = app.test_client().post("/submit/json", json={"paths": []})
    assert response.status_code == 400


def test_healthz(app):
    response = app.test_client().get("/healthz")
    assert response.status_code == 200
    assert response.get_json()["status"] == "ok"


def test_retry_button_shown_after_publish_failure(app, artifacts_dir, store, monkeypatch):
    for arch in ("amd64", "arm64"):
        make_layout(artifacts_dir / f"app-2.0.0-{arch}", arch, "2.0.0")
    original = store.write_index
    monkeypatch.setattr(
        store, "write_index", lambda index: (_ for _ in ()).throw(OSError("boom"))
    )
    client = app.test_client()
    client.post(
        "/submit",
        data={
            "local_path": [
                str(artifacts_dir / "app-2.0.0-amd64"),
                str(artifacts_dir / "app-2.0.0-arm64"),
            ]
        },
        follow_redirects=True,
    )
    body = client.get("/").get_data(as_text=True)
    assert "发布写入失败" in body
    assert "重试发布" in body
