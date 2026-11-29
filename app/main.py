"""FastAPI surface for the git merge queue."""
from __future__ import annotations

import os
import shutil
import tempfile
from contextlib import asynccontextmanager

import anyio
from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse

from . import gitops
from .models import BundleRequest, ReportRequest, SubmitRequest
from .queue import BundleRejected, MergeConflict, MergeQueue, QueueError


_STATE_DISABLE_VALUES = {"", "off", "none", "false", "disabled"}

_BUNDLE_CHUNK_SIZE = 256 * 1024


async def _stream_and_cleanup(path: str, workdir: str):
    """Yield the bundle file, then remove the temporary packaging directory —
    on completion, on error, and when the client disconnects mid-download."""
    try:
        async with await anyio.open_file(path, "rb") as fh:
            while True:
                chunk = await fh.read(_BUNDLE_CHUNK_SIZE)
                if not chunk:
                    break
                yield chunk
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _resolve_state_path(param: str | None) -> str | None:
    if param is not None:
        return None if param.strip().lower() in _STATE_DISABLE_VALUES else param
    env = os.environ.get("STATE_PATH")
    if env is None:
        return "AUTO"  # <git-dir>/merge-queue-state.json
    return None if env.strip().lower() in _STATE_DISABLE_VALUES else env


def create_app(
    repo: str | None = None,
    main_branch: str | None = None,
    state_path: str | None = None,
    wait_seconds: float | None = None,
) -> FastAPI:
    repo = repo or os.environ.get("REPO_PATH", ".")
    main_branch = main_branch or os.environ.get("MAIN_BRANCH", "main")
    if wait_seconds is None:
        wait_seconds = float(os.environ.get("STARTUP_WAIT_SECONDS", "30"))

    mq = MergeQueue(repo=repo, main_branch=main_branch, state_path=_resolve_state_path(state_path))

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await mq.start(wait_seconds=wait_seconds)
        yield

    app = FastAPI(title="git-merge-queue", version="1.0.0", lifespan=lifespan)
    app.state.mq = mq

    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    @app.get("/")
    async def index():
        return {
            "service": "git-merge-queue",
            "repo": mq.repo,
            "main_branch": mq.main_branch,
            "endpoints": {
                "submit": "POST /queue",
                "queue": "GET /queue",
                "ci_jobs": "GET /ci/jobs",
                "ci_report": "POST /ci/report",
                "ci_bundle": "POST /ci/bundle",
                "cancel": "DELETE /queue/{item_id}",
                "rebuild": "POST /admin/rebuild",
            },
        }

    @app.post("/queue", status_code=201)
    async def submit(req: SubmitRequest):
        """Enqueue a commit SHA from a developer branch."""
        try:
            item = await mq.submit(req.sha)
        except MergeConflict as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={"error": "merge_conflict", "conflicts": exc.files, "message": str(exc)},
            )
        except QueueError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc))
        return mq._view(item, position=len(mq.items))

    @app.get("/queue")
    async def get_queue():
        """Current main, active items (in order) and recent terminal history."""
        return await mq.queue_view()

    @app.get("/ci/jobs")
    async def ci_jobs():
        """Pending queue items and the candidate SHA to test for each."""
        return await mq.jobs_view()

    @app.post("/ci/report")
    async def ci_report(req: ReportRequest):
        """Report the test result for one (item, candidate) pair."""
        return await mq.report(req.item_id, req.candidate, req.success, req.detail)

    @app.post("/ci/bundle")
    async def ci_bundle(req: BundleRequest):
        """Incremental git bundle of the requested candidates, for CI workers
        that cannot pull from this repository directly.

        The bundle names each candidate `refs/merge-queue/<id>` and contains
        only the objects missing from `req.baseline`, so a worker holding
        just the baseline and its full history can fetch from it. The batch
        is validated and snapshotted atomically; packaging and download run
        outside the queue lock, so enqueue/cancel/report proceed meanwhile.
        """
        try:
            refs = await mq.plan_bundle(
                req.baseline, [(i.id, i.candidate) for i in req.items]
            )
        except BundleRejected as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={"error": "bundle_rejected", "problems": exc.problems},
            ) from exc
        workdir = tempfile.mkdtemp(prefix="merge-queue-bundle-")
        try:
            bundle_path = await gitops.create_bundle(mq.repo, req.baseline, refs, workdir)
        except gitops.GitError as exc:
            shutil.rmtree(workdir, ignore_errors=True)
            raise HTTPException(
                status_code=500,
                detail={"error": "bundle_failed", "message": str(exc)},
            ) from exc
        return StreamingResponse(
            _stream_and_cleanup(bundle_path, workdir),
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": 'attachment; filename="candidates.bundle"',
                "Content-Length": str(os.path.getsize(bundle_path)),
            },
        )

    @app.delete("/queue/{item_id}")
    async def cancel(item_id: int):
        result = await mq.cancel(item_id)
        if result is None:
            raise HTTPException(status_code=404, detail=f"item {item_id} not found or not active")
        return result

    @app.post("/admin/rebuild")
    async def rebuild():
        return await mq.rebuild_all()

    return app


app = create_app()
