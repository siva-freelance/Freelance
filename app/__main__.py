"""CLI entry point: `python -m app`."""

import uvicorn

from app.config.settings import get_settings


def main() -> None:
    cfg = get_settings()
    uvicorn.run("app.main:app", host=cfg.app_host, port=cfg.app_port, reload=cfg.app_env == "development")


if __name__ == "__main__":
    main()
