"""End-to-end tests of the CI candidate-bundle download API."""
import asyncio
import glob
import os
import shutil
import tempfile
from pathlib import Path

from conftest import commit_on_branch, enqueue, report, run_git

from app import gitops
from app.main import _stream_and_cleanup
from app.queue import MergeQueue


def request_bundle(client, baseline, items):
    return client.post(
        "/ci/bundle",
        json={
            "baseline": baseline,
            "items": [{"id": i["id"], "candidate": i["candidate"]} for i in items],
        },
    )


def temp_bundle_dirs():
    return set(glob.glob(os.path.join(tempfile.gettempdir(), "merge-queue-bundle-*")))


def test_bundle_fetch_into_baseline_only_repo(client, repo, tmp_path):
    sha_a = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    sha_b = commit_on_branch(repo, "feat-b", {"b.txt": "B\n"})
    item_a = enqueue(client, sha_a)
    item_b = enqueue(client, sha_b)
    baseline = run_git(repo, "rev-parse", "main")

    response = request_bundle(client, baseline, [item_a, item_b])
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/octet-stream"
    assert "candidates.bundle" in response.headers["content-disposition"]
    bundle = tmp_path / "candidates.bundle"
    bundle.write_bytes(response.content)

    # refs are named by queue item id and point at the accepted candidates
    heads = run_git(repo, "bundle", "list-heads", str(bundle))
    assert f"{item_a['candidate']} refs/merge-queue/{item_a['id']}" in heads
    assert f"{item_b['candidate']} refs/merge-queue/{item_b['id']}" in heads

    # a worker holding only the baseline and its full history
    worker = tmp_path / "worker"
    run_git(tmp_path, "clone", "-q", "--no-local", str(repo), str(worker))
    assert run_git(worker, "rev-parse", "HEAD") == baseline
    assert run_git(worker, "for-each-ref", "refs/merge-queue/") == ""

    # the bundle is incremental: it verifies against the baseline-only repo
    # and lists the baseline as its prerequisite
    verify = run_git(worker, "bundle", "verify", str(bundle))
    assert baseline in verify

    run_git(worker, "fetch", "-q", str(bundle), "refs/merge-queue/*:refs/merge-queue/*")
    assert run_git(worker, "rev-parse", f"refs/merge-queue/{item_a['id']}") == item_a["candidate"]
    assert run_git(worker, "rev-parse", f"refs/merge-queue/{item_b['id']}") == item_b["candidate"]
    # candidates accumulate in queue order, and the worker can read their trees
    assert run_git(worker, "show", f"refs/merge-queue/{item_b['id']}:a.txt") == "A"
    assert run_git(worker, "show", f"refs/merge-queue/{item_b['id']}:b.txt") == "B"


def test_bundle_rejects_unknown_or_inactive_item(client, repo):
    sha = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    item = enqueue(client, sha)
    baseline = run_git(repo, "rev-parse", "main")

    ghost = {"id": 999, "candidate": item["candidate"]}
    response = request_bundle(client, baseline, [ghost])
    assert response.status_code == 409
    problems = response.json()["detail"]["problems"]
    assert problems[0]["item_id"] == 999
    assert "not active" in problems[0]["reason"]

    # a promoted item is no longer active either
    report(client, item, True)
    response = request_bundle(client, baseline, [item])
    assert response.status_code == 409
    assert "not active" in response.json()["detail"]["problems"][0]["reason"]


def test_bundle_rejects_candidate_mismatch(client, repo):
    sha = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    item = enqueue(client, sha)
    baseline = run_git(repo, "rev-parse", "main")

    stale = {"id": item["id"], "candidate": "0" * 40}
    response = request_bundle(client, baseline, [stale])
    assert response.status_code == 409
    problem = response.json()["detail"]["problems"][0]
    assert "does not match" in problem["reason"]
    assert problem["current_candidate"] == item["candidate"]


def test_bundle_rejects_item_not_pending_test(client, repo):
    sha_a = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    sha_b = commit_on_branch(repo, "feat-b", {"b.txt": "B\n"})
    enqueue(client, sha_a)
    item_b = enqueue(client, sha_b)
    baseline = run_git(repo, "rev-parse", "main")

    # B passes while the head is still pending: B stays active but is no
    # longer waiting to be tested.
    report(client, item_b, True)
    response = request_bundle(client, baseline, [item_b])
    assert response.status_code == 409
    problem = response.json()["detail"]["problems"][0]
    assert "not pending test" in problem["reason"]
    assert "passed" in problem["reason"]


def test_bundle_rejects_non_ancestor_baseline(client, repo):
    sha = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    item = enqueue(client, sha)
    # a commit that is not part of the candidate's history
    side = commit_on_branch(repo, "side", {"side.txt": "S\n"})

    response = request_bundle(client, side, [item])
    assert response.status_code == 409
    assert "not an ancestor" in response.json()["detail"]["problems"][0]["reason"]


def test_bundle_rejects_candidate_already_contained(client, repo):
    sha = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    item = enqueue(client, sha)

    # baseline == candidate: nothing would be left to transfer
    response = request_bundle(client, item["candidate"], [item])
    assert response.status_code == 409
    assert "already contained" in response.json()["detail"]["problems"][0]["reason"]


def test_bundle_rejects_unknown_baseline(client, repo):
    sha = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    item = enqueue(client, sha)

    response = request_bundle(client, "1" * 40, [item])
    assert response.status_code == 409
    assert "unknown baseline" in response.json()["detail"]["problems"][0]["reason"]


def test_bundle_rejects_duplicate_item_ids(client, repo):
    sha = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    item = enqueue(client, sha)
    baseline = run_git(repo, "rev-parse", "main")

    response = request_bundle(client, baseline, [item, item])
    assert response.status_code == 409
    assert "duplicate" in response.json()["detail"]["problems"][0]["reason"]


def test_bundle_batch_is_rejected_atomically(client, repo):
    """One bad item refuses the whole batch: no bundle, no leftovers."""
    sha_a = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    sha_b = commit_on_branch(repo, "feat-b", {"b.txt": "B\n"})
    item_a = enqueue(client, sha_a)
    item_b = enqueue(client, sha_b)
    baseline = run_git(repo, "rev-parse", "main")

    before = temp_bundle_dirs()
    bad_b = {"id": item_b["id"], "candidate": "0" * 40}
    response = request_bundle(client, baseline, [item_a, bad_b])
    assert response.status_code == 409
    assert response.headers["content-type"].startswith("application/json")
    assert temp_bundle_dirs() == before


def test_bundle_request_shape_validated(client, repo):
    baseline = run_git(repo, "rev-parse", "main")
    assert client.post("/ci/bundle", json={"baseline": "xyz", "items": []}).status_code == 422
    assert client.post("/ci/bundle", json={"baseline": baseline, "items": []}).status_code == 422
    bad = {"baseline": baseline, "items": [{"id": 1, "candidate": "short"}]}
    assert client.post("/ci/bundle", json=bad).status_code == 422


def test_bundle_download_cleans_temp_dir(client, repo):
    sha = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    item = enqueue(client, sha)
    baseline = run_git(repo, "rev-parse", "main")

    before = temp_bundle_dirs()
    response = request_bundle(client, baseline, [item])
    assert response.status_code == 200
    assert response.content.startswith(b"# v2 git bundle")
    assert temp_bundle_dirs() == before  # nothing left behind


def test_bundle_packaging_failure_cleans_up_and_reports(client, repo, monkeypatch):
    sha = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    item = enqueue(client, sha)
    baseline = run_git(repo, "rev-parse", "main")

    async def boom(*args, **kwargs):
        raise gitops.GitError(("bundle", "create"), 128, "simulated failure")

    monkeypatch.setattr("app.main.gitops.create_bundle", boom)
    before = temp_bundle_dirs()
    response = request_bundle(client, baseline, [item])
    assert response.status_code == 500
    assert response.json()["detail"]["error"] == "bundle_failed"
    assert "simulated failure" in response.json()["detail"]["message"]
    assert temp_bundle_dirs() == before


def test_stream_cleanup_on_interrupted_download(tmp_path):
    """If the client goes away mid-download the temp dir is still removed."""
    workdir = tmp_path / "work"
    workdir.mkdir()
    payload = workdir / "candidates.bundle"
    payload.write_bytes(b"x" * (300 * 1024))  # larger than one chunk

    async def run():
        stream = _stream_and_cleanup(str(payload), str(workdir))
        assert await stream.__anext__()  # first chunk sent, then the client drops
        await stream.aclose()

    asyncio.run(run())
    assert not workdir.exists()


def test_bundle_snapshot_is_from_acceptance_time(repo, tmp_path):
    """Candidates cancelled/rebuilt after acceptance keep their accepted SHAs
    inside the bundle."""
    sha_a = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    sha_b = commit_on_branch(repo, "feat-b", {"b.txt": "B\n"})
    baseline = run_git(repo, "rev-parse", "main")

    async def run():
        mq = MergeQueue(repo=str(repo), state_path="")
        await mq.start(wait_seconds=0)
        item_a = await mq.submit(sha_a)
        item_b = await mq.submit(sha_b)
        cand_a, cand_b = item_a.candidate, item_b.candidate
        refs = await mq.plan_bundle(baseline, [(item_a.id, cand_a), (item_b.id, cand_b)])
        # the head fails *after* acceptance: A is dropped, B is rebuilt with
        # a new candidate and the old refs/merge-queue/* are gone or moved
        await mq.report(item_a.id, cand_a, False, "boom")
        rebuilt_b = mq.items[0].candidate
        assert rebuilt_b != cand_b
        workdir = tempfile.mkdtemp(prefix="merge-queue-bundle-")
        try:
            path = await gitops.create_bundle(str(repo), baseline, refs, workdir)
            return item_a.id, item_b.id, cand_a, cand_b, rebuilt_b, Path(path).read_bytes()
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    id_a, id_b, cand_a, cand_b, rebuilt_b, data = asyncio.run(run())
    bundle = tmp_path / "snapshot.bundle"
    bundle.write_bytes(data)
    heads = run_git(repo, "bundle", "list-heads", str(bundle))
    assert f"{cand_a} refs/merge-queue/{id_a}" in heads  # cancelled item
    assert f"{cand_b} refs/merge-queue/{id_b}" in heads  # old candidate
    assert rebuilt_b not in heads


def test_queue_operations_proceed_during_packaging(repo):
    """Packaging does not hold the queue lock: enqueue, cancel and CI reports
    are processed while a bundle is being built."""
    sha_a = commit_on_branch(repo, "feat-a", {"a.txt": "A\n"})
    sha_b = commit_on_branch(repo, "feat-b", {"b.txt": "B\n"})
    sha_c = commit_on_branch(repo, "feat-c", {"c.txt": "C\n"})
    baseline = run_git(repo, "rev-parse", "main")

    async def run():
        mq = MergeQueue(repo=str(repo), state_path="")
        await mq.start(wait_seconds=0)
        item_a = await mq.submit(sha_a)
        item_b = await mq.submit(sha_b)
        cand_a, cand_b = item_a.candidate, item_b.candidate
        refs = await mq.plan_bundle(baseline, [(item_a.id, cand_a), (item_b.id, cand_b)])
        workdir = tempfile.mkdtemp(prefix="merge-queue-bundle-")
        bundle_path = None
        try:
            bundle_path, item_c, cancelled = await asyncio.gather(
                gitops.create_bundle(str(repo), baseline, refs, workdir),
                mq.submit(sha_c),
                mq.cancel(item_a.id),
            )
            data = Path(bundle_path).read_bytes()
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
        # the queue kept moving: A left, C joined, B was rebuilt
        assert cancelled["removed"] == item_a.id
        assert [i.id for i in mq.items] == [item_b.id, item_c.id]
        return item_a.id, item_b.id, cand_a, cand_b, data

    id_a, id_b, cand_a, cand_b, data = asyncio.run(run())
    bundle = Path(tempfile.mkdtemp()) / "concurrent.bundle"
    bundle.write_bytes(data)
    heads = run_git(repo, "bundle", "list-heads", str(bundle))
    assert f"{cand_a} refs/merge-queue/{id_a}" in heads
    assert f"{cand_b} refs/merge-queue/{id_b}" in heads
