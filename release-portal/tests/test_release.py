import json

from app.oci import blob_file
from app.release import OUTCOME_ACCEPTED, OUTCOME_DUPLICATE, OUTCOME_REJECTED
from app.versions import classify_name

from conftest import blob_path, make_layout


def submit_layout(manager, layout_root, arch, version):
    name = f"app-{version}-{arch}"
    return manager.submit(layout_root, classify_name(name), name)


def current_tag(app):
    store = app.extensions["store"]
    index = store.read_index()
    tagged = store.tag_descriptors(index)
    return tagged.get("latest")


def test_single_arch_is_staged_but_not_published(app, manager, tmp_path):
    layout = make_layout(tmp_path / "app-1.0.0-amd64", "amd64", "1.0.0")
    result = submit_layout(manager, layout["root"], "amd64", "1.0.0")
    assert result.outcome == OUTCOME_ACCEPTED
    assert result.published is False
    state = app.extensions["store"].read_state()
    assert "amd64" in state["versions"]["1.0.0"]["arches"]
    assert state["current"] is None


def test_both_arches_publish_automatically(app, manager, tmp_path):
    store = app.extensions["store"]
    amd = make_layout(tmp_path / "app-1.0.0-amd64", "amd64", "1.0.0")
    arm = make_layout(tmp_path / "app-1.0.0-arm64", "arm64", "1.0.0")
    assert not submit_layout(manager, amd["root"], "amd64", "1.0.0").published
    result = submit_layout(manager, arm["root"], "arm64", "1.0.0")
    assert result.published
    state = store.read_state()
    assert state["current"]["version"] == "1.0.0"
    descriptor = current_tag(app)
    assert descriptor is not None
    assert descriptor["annotations"]["org.opencontainers.image.version"] == "1.0.0"
    # The tag points at a nested OCI index with both manifests.
    published = json.loads(blob_file(store.root, descriptor["digest"]).read_text())
    assert published["mediaType"] == "application/vnd.oci.image.index.v1+json"
    assert {m["platform"]["architecture"] for m in published["manifests"]} == {
        "amd64",
        "arm64",
    }
    assert {m["digest"] for m in published["manifests"]} == {
        amd["manifest"],
        arm["manifest"],
    }
    # Blobs from both architectures are in the shared store.
    for digest in amd["layers"] + arm["layers"] + [amd["manifest"], arm["manifest"]]:
        assert blob_file(store.root, digest).is_file()


def test_duplicate_arch_keeps_first_verified(app, manager, tmp_path):
    store = app.extensions["store"]
    first = make_layout(tmp_path / "a" / "app-1.0.0-amd64", "amd64", "1.0.0", layers=1)
    second = make_layout(tmp_path / "b" / "app-1.0.0-amd64", "amd64", "1.0.0", layers=2)
    submit_layout(manager, first["root"], "amd64", "1.0.0")
    result = submit_layout(manager, second["root"], "amd64", "1.0.0")
    assert result.outcome == OUTCOME_DUPLICATE
    state = store.read_state()
    assert (
        state["versions"]["1.0.0"]["arches"]["amd64"]["manifestDigest"]
        == first["manifest"]
    )
    # The rejected second artifact's blobs were never ingested.
    assert not blob_file(store.root, second["manifest"]).exists()


def test_name_arch_must_match_artifact(app, manager, tmp_path):
    layout = make_layout(tmp_path / "app-1.0.0-amd64", "amd64", "1.0.0")
    result = manager.submit(
        layout["root"], classify_name("app-1.0.0-arm64"), "app-1.0.0-arm64"
    )
    assert result.outcome == OUTCOME_REJECTED
    assert "实际是 amd64" in result.detail


def test_rejected_artifact_is_recorded_and_not_staged(app, manager, tmp_path):
    layout = make_layout(tmp_path / "app-1.0.0-amd64", "amd64", "1.0.0")
    blob_path(layout["root"], layout["config"]).unlink()
    result = submit_layout(manager, layout["root"], "amd64", "1.0.0")
    assert result.outcome == OUTCOME_REJECTED
    store = app.extensions["store"]
    assert "1.0.0" not in store.read_state()["versions"]
    attempts = store.attempts_for("1.0.0")
    assert attempts and attempts[-1]["outcome"] == "rejected"


def test_tag_only_moves_to_higher_version(app, manager, tmp_path):
    store = app.extensions["store"]
    for arch in ("amd64", "arm64"):
        layout = make_layout(tmp_path / f"v3-{arch}", arch, "3.0.0")
        submit_layout(manager, layout["root"], arch, "3.0.0")
    assert store.read_state()["current"]["version"] == "3.0.0"
    for arch in ("amd64", "arm64"):
        layout = make_layout(tmp_path / f"v2-{arch}", arch, "2.0.0")
        submit_layout(manager, layout["root"], arch, "2.0.0")
    state = store.read_state()
    assert state["current"]["version"] == "3.0.0"
    # The lower version is still complete and recorded, just not published.
    assert set(state["versions"]["2.0.0"]["arches"]) == {"amd64", "arm64"}


def test_newer_version_publishes_while_older_incomplete(app, manager, tmp_path):
    store = app.extensions["store"]
    # 1.5.0 only gets amd64 and stays incomplete.
    old = make_layout(tmp_path / "old-amd64", "amd64", "1.5.0")
    submit_layout(manager, old["root"], "amd64", "1.5.0")
    # 2.0.0 is complete and publishes normally.
    for arch in ("amd64", "arm64"):
        new = make_layout(tmp_path / f"new-{arch}", arch, "2.0.0")
        submit_layout(manager, new["root"], arch, "2.0.0")
    state = store.read_state()
    assert state["current"]["version"] == "2.0.0"
    assert state["versions"]["1.5.0"]["arches"].keys() == {"amd64"}


def test_version_view_reports_missing_arch(app, manager, tmp_path):
    layout = make_layout(tmp_path / "app-1.5.0-arm64", "arm64", "1.5.0")
    submit_layout(manager, layout["root"], "arm64", "1.5.0")
    rows = app.extensions["store"].version_view()
    assert rows[0]["version"] == "1.5.0"
    assert rows[0]["missing"] == ["amd64"]
    assert not rows[0]["complete"]


def test_failed_publish_keeps_current_tag_and_can_be_retried(
    app, manager, tmp_path, monkeypatch
):
    store = app.extensions["store"]
    # Publish 1.0.0 first.
    for arch in ("amd64", "arm64"):
        layout = make_layout(tmp_path / f"v1-{arch}", arch, "1.0.0")
        submit_layout(manager, layout["root"], arch, "1.0.0")
    first_current = store.read_state()["current"]
    assert first_current["version"] == "1.0.0"
    index_before = (store.root / "index.json").read_bytes()

    # 2.0.0 has both arches but the tag write fails.
    original = store.write_index

    def boom(index):
        raise OSError("disk full")

    monkeypatch.setattr(store, "write_index", boom)
    for arch in ("amd64", "arm64"):
        layout = make_layout(tmp_path / f"v2-{arch}", arch, "2.0.0")
        result = submit_layout(manager, layout["root"], arch, "2.0.0")
    assert result.published is False
    assert result.publish_error
    state = store.read_state()
    assert state["current"]["version"] == "1.0.0"
    assert state["versions"]["2.0.0"]["publishError"]
    assert (store.root / "index.json").read_bytes() == index_before

    # Re-submitting the already verified artifact retries publication.
    monkeypatch.setattr(store, "write_index", original)
    again = make_layout(tmp_path / "v2b-amd64", "amd64", "2.0.0")
    result = submit_layout(manager, again["root"], "amd64", "2.0.0")
    assert result.outcome == OUTCOME_DUPLICATE
    assert result.published
    assert store.read_state()["current"]["version"] == "2.0.0"


def test_retry_publish_endpoint_republishes(app, manager, tmp_path, monkeypatch):
    store = app.extensions["store"]
    original = store.write_index
    monkeypatch.setattr(
        store, "write_index", lambda index: (_ for _ in ()).throw(OSError("nope"))
    )
    for arch in ("amd64", "arm64"):
        layout = make_layout(tmp_path / f"v1-{arch}", arch, "1.0.0")
        submit_layout(manager, layout["root"], arch, "1.0.0")
    assert store.read_state()["current"] is None
    monkeypatch.setattr(store, "write_index", original)
    client = app.test_client()
    response = client.post("/publish/retry/1.0.0", follow_redirects=True)
    assert response.status_code == 200
    assert store.read_state()["current"]["version"] == "1.0.0"


def test_publish_detects_vanished_blob(app, manager, tmp_path):
    store = app.extensions["store"]
    layouts = {}
    for arch in ("amd64", "arm64"):
        layout = make_layout(tmp_path / f"v1-{arch}", arch, "1.0.0")
        layouts[arch] = layout
    submit_layout(manager, layouts["amd64"]["root"], "amd64", "1.0.0")
    # Delete one of amd64's layers from the article store and shared store.
    digest = layouts["amd64"]["layers"][0]
    for base in (store.root, store.artifact_dir_for("1.0.0", "amd64")):
        blob_path(base, digest).unlink(missing_ok=True)
    result = submit_layout(manager, layouts["arm64"]["root"], "arm64", "1.0.0")
    assert result.published is False
    assert result.publish_error
    assert store.read_state()["current"] is None


def test_retry_publish_incomplete_version_is_refused(app, manager, tmp_path):
    layout = make_layout(tmp_path / "v1-amd64", "amd64", "1.0.0")
    submit_layout(manager, layout["root"], "amd64", "1.0.0")
    result = manager.retry_publish("1.0.0")
    assert result.outcome == OUTCOME_REJECTED
    assert "缺少架构" in result.detail


def test_state_write_failure_rolls_tag_back(app, manager, tmp_path, monkeypatch):
    store = app.extensions["store"]
    for arch in ("amd64", "arm64"):
        layout = make_layout(tmp_path / f"v1-{arch}", arch, "1.0.0")
        submit_layout(manager, layout["root"], arch, "1.0.0")
    previous = store.read_state()["current"]
    assert previous["version"] == "1.0.0"
    index_before = (store.root / "index.json").read_bytes()

    original_state_write = store.write_state
    calls = {"n": 0}

    def flaky(state):
        # Let the failure bookkeeping succeed but fail the success write.
        calls["n"] += 1
        if state.get("current") and state["current"].get("version") == "2.0.0":
            raise OSError("state disk full")
        return original_state_write(state)

    for arch in ("amd64", "arm64"):
        layout = make_layout(tmp_path / f"v2-{arch}", arch, "2.0.0")
        if arch == "amd64":
            submit_layout(manager, layout["root"], arch, "2.0.0")
            continue
        monkeypatch.setattr(store, "write_state", flaky)
        result = submit_layout(manager, layout["root"], arch, "2.0.0")
    monkeypatch.setattr(store, "write_state", original_state_write)
    assert result.published is False
    assert result.publish_error
    # The on-disk index still resolves to the old version.
    assert (store.root / "index.json").read_bytes() == index_before
    assert store.read_state()["current"]["version"] == "1.0.0"


def test_reconcile_jumps_to_highest_complete_version(app, manager, tmp_path):
    """Several complete versions must not make the tag flip through each."""

    store = app.extensions["store"]
    # Stage 1.0.0 fully, then 2.0.0 fully, without publishing either by hand.
    for version in ("1.0.0", "2.0.0"):
        for arch in ("amd64", "arm64"):
            layout = make_layout(
                tmp_path / f"{version}-{arch}", arch, version
            )
            report = manager.verify_directory(layout["root"])
            with store.lock():
                state = store.read_state()
                stored = store.record_artifact(
                    report, version, arch, f"a-{version}-{arch}"
                )
                state.setdefault("versions", {}).setdefault(
                    version, {"arches": {}}
                )["arches"][arch] = stored.to_dict()
                store.write_state(state)
    manager.reconcile()
    assert store.read_state()["current"]["version"] == "2.0.0"
    history = store.read_state()["history"]
    assert len(history) == 1
