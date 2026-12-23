"""`python -m mirror` serves; with arguments it runs a pod-side command (cli.py)."""
import logging
import os
import sys

import uvicorn

from . import cli
from .api import create_app
from .config import Config


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=os.environ.get("MIRROR_LOG_LEVEL", "INFO"))
    argv = sys.argv[1:] if argv is None else argv
    if argv:
        sys.exit(cli.main(argv, os.environ))
    config = Config.from_env(os.environ)
    try:
        # Held for as long as we serve, and taken before the database is opened.
        with cli.server_lock(config):
            uvicorn.run(create_app(config), host="0.0.0.0", port=config.port,
                        access_log=False)
    except cli.ServiceRunning as e:
        sys.exit(str(e))


if __name__ == "__main__":
    main()
