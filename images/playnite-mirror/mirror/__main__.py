import logging
import os

import uvicorn

from .config import Config


def main() -> None:
    logging.basicConfig(level=os.environ.get("MIRROR_LOG_LEVEL", "INFO"))
    config = Config.from_env(os.environ)
    # The application factory arrives with the API task; it reads the same environment.
    uvicorn.run("mirror.app:create_app", factory=True, host="0.0.0.0", port=config.port,
                access_log=False)


if __name__ == "__main__":
    main()
