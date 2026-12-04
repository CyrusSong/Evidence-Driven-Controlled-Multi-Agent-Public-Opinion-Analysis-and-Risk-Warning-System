"""Run persistent workbench jobs outside of the API process."""

import argparse
import functools
import logging
import os
from pathlib import Path

import anyio
from app.progress import ProgressBroker
from app.workbench.service import WorkbenchService

ROOT = Path(__file__).resolve().parent.parent
logger = logging.getLogger(__name__)


async def run_worker(service: WorkbenchService, broker: ProgressBroker, *, once: bool = False) -> None:
    def publish(workspace_id: str, job: dict) -> None:
        try:
            anyio.from_thread.run(broker.publish, workspace_id, job["job_id"], job)
        except Exception:
            logger.warning("Could not publish progress for job %s", job["job_id"], exc_info=True)

    try:
        while True:
            try:
                claimed = await anyio.to_thread.run_sync(functools.partial(
                    service.run_pending_jobs, limit=1, on_snapshot=publish,
                ))
            except Exception:
                if once:
                    raise
                logger.exception("Workbench queue polling failed")
                await anyio.sleep(3)
                continue
            if once:
                return
            if not claimed:
                await anyio.sleep(1)
    finally:
        await broker.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="Process at most one job and exit")
    options = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    state_dir = Path(os.getenv("SHANGYU_STATE_DIR", ROOT / "var/workbench"))
    fixture_path = Path(os.getenv("SHANGYU_FIXTURE_PATH", ROOT / "data/cpsc_powerbank_seed.json"))
    core_url = os.getenv("SHANGYU_CORE_URL")
    runner = None
    if core_url:
        from app.workbench.core_bridge import LegacyResearchRunner

        runner = LegacyResearchRunner(core_url)
    service = WorkbenchService(
        db_path=state_dir / "workbench.sqlite3", fixture_path=fixture_path,
        mysql_url=os.getenv("SHANGYU_MYSQL_URL"), run_analysis=runner,
    )
    broker = ProgressBroker(os.getenv("SHANGYU_REDIS_URL"))
    anyio.run(functools.partial(run_worker, service, broker, once=options.once))


if __name__ == "__main__":
    main()
