"""`python -m gamelib`: the service under uvicorn, with the process's logging set up first."""
import logging
import os
from collections.abc import Mapping

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"


def configure_logging(env: Mapping[str, str]) -> None:
    """Root logging to stderr at `GAMELIB_LOG_LEVEL` (a level name, default INFO). uvicorn's loggers keep their
    own handlers and level and do not propagate to the root, so nothing is logged twice."""
    level = (env.get("GAMELIB_LOG_LEVEL") or "INFO").strip().upper()
    if level not in logging.getLevelNamesMapping():
        raise ValueError("GAMELIB_LOG_LEVEL: expected DEBUG, INFO, WARNING, ERROR or CRITICAL")
    logging.basicConfig(level=level, format=LOG_FORMAT)


def main() -> None:
    import uvicorn

    from .api import create_app
    from .config import Settings

    configure_logging(os.environ)
    settings = Settings.from_env(os.environ)
    uvicorn.run(create_app(settings), host="0.0.0.0", port=settings.port)


if __name__ == "__main__":
    main()
