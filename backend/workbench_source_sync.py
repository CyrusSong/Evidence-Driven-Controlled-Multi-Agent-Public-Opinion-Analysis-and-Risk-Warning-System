"""Run the optional append-only evidence source synchronizer."""

import argparse
import json
import logging
import os
import time
from pathlib import Path

from pydantic import ValidationError

from app.workbench.service import WorkbenchService
from app.workbench.source_sync import FeedError, SourceRegistry, load_source_config

ROOT = Path(__file__).resolve().parent.parent
logger = logging.getLogger(__name__)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--state-dir", type=Path)
    parser.add_argument("--once", action="store_true", help="Process one batch and exit")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)

    state_dir = args.state_dir or Path(os.getenv("SHANGYU_STATE_DIR", ROOT / "var/workbench"))
    mysql_url = os.getenv("SHANGYU_MYSQL_URL")
    db_path = state_dir / "workbench.sqlite3"
    try:
        config = load_source_config(args.config)
        registry = SourceRegistry(db_path, mysql_url=mysql_url)
        registry.register(config)
    except (OSError, ValidationError, FeedError) as error:
        logger.error("Source registration failed (%s)", type(error).__name__)
        return 2

    workbench = WorkbenchService(
        db_path=db_path, fixture_path=ROOT / "data/cpsc_powerbank_seed.json", mysql_url=mysql_url,
    )
    try:
        while True:
            result = registry.sync_once(config, workbench)
            if args.once or result["status"] not in {"idle", "backoff"}:
                print(json.dumps(result, ensure_ascii=True), flush=True)
            if args.once:
                return 1 if result["status"] in {"failed", "backoff"} else 0
            time.sleep(config.poll_seconds)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
