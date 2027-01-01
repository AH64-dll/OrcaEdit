"""The separate process behind ``kernel.jobs``. Started by it, never by hand."""
from __future__ import annotations

import asyncio
import os
import signal
import sys
import traceback
from pathlib import Path
from typing import Any

from open_edit.kernel import jobs


async def run_render(project: Path, job_id: str, args: dict[str, Any], *, output_project: Path | None = None) -> dict[str, Any]:
    """Export through the normal render service and return its finished job as a dict."""
    from open_edit.kernel.render_jobs import DEFAULT_RENDER_JOB_SERVICE as service
    from open_edit.kernel.render_jobs import public_job

    job = service.enqueue(project.name, project, args.get("mode") or "final", expected_revision=args.get("expected_revision"),
                          encoder_backend=args.get("encoder"), params=args.get("params") or None)
    jobs.write(project, job_id, render_job_id=job.job_id, status="running")
    try:
        job = await service.wait(project, job.job_id)
    except asyncio.CancelledError:
        await service.cancel(project, job.job_id)
        raise
    if job.status != "succeeded" or job.result is None:
        raise RuntimeError(job.error or f"render ended as {job.status}")
    if args.get("output_path"):
        from open_edit.kernel.make_video import publish

        await asyncio.to_thread(publish, Path(job.result["output_path"]), Path(args["output_path"]),
                                project=output_project or project)
    return {**public_job(job, include_details=False), "result": job.result}


async def _work(project: Path, job_id: str, kind: str, args: dict[str, Any]) -> dict[str, Any]:
    if kind == "render":
        done = await run_render(project, job_id, args)
        return {"render_job_id": done["job_id"], "output": args.get("output_path") or done["output_path"]}
    from open_edit.kernel.make_video import build

    async def export(options: dict[str, Any]) -> dict[str, Any]:
        return await run_render(project, job_id, options)

    return await build(project, args, export)


async def _main(project: Path, job_id: str) -> int:
    job = jobs.read(project, job_id)
    if job is None or job["status"] in jobs.DONE:
        return 1
    jobs.write(project, job_id, pid=os.getpid(), status="running")
    task = asyncio.create_task(_work(project, job_id, job["kind"], job["args"]))
    if os.name == "posix":
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    try:
        result = await task
    except asyncio.CancelledError:
        # cancel() records its own answer before it stops this process, and that one stays.
        jobs.write(project, job_id, status="failed", error=jobs.INTERRUPTED)
        return 1
    except Exception as exc:
        traceback.print_exc()
        problems = getattr(exc, "problems", None)
        jobs.write(project, job_id, status="failed", error=str(exc) or type(exc).__name__, **({"problems": problems} if problems else {}))
        return 1
    jobs.write(project, job_id, status="succeeded", result=result)
    return 0


def main() -> int:
    from open_edit.runtime import activate

    activate()
    project, job_id = Path(sys.argv[1]), sys.argv[2]
    code = asyncio.run(_main(project, job_id))
    sys.stdout.flush()
    os._exit(code)  # a stuck helper thread must not keep a finished job alive


if __name__ == "__main__":
    main()
