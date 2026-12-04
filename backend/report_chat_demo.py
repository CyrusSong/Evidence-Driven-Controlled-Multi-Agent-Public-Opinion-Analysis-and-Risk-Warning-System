"""Start the local report conversation demo with the bundled public fixture."""

import argparse
from pathlib import Path

import uvicorn
from app.report_chat.router import create_router
from fastapi import FastAPI

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_FIXTURE = PROJECT_ROOT / "data" / "cpsc_powerbank_seed.json"
DEFAULT_DATABASE = PROJECT_ROOT / "var" / "report_chat.sqlite3"


def create_app(
    *, db_path: Path = DEFAULT_DATABASE, fixture_path: Path = DEFAULT_FIXTURE
) -> FastAPI:
    app = FastAPI(title="尚舆 · 报告证据问答", version="0.1.0", docs_url="/")
    app.include_router(create_router(db_path=db_path, fixture_path=fixture_path))

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--database", type=Path, default=DEFAULT_DATABASE)
    args = parser.parse_args()
    uvicorn.run(create_app(db_path=args.database), host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
