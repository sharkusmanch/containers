import logging
import os

import uvicorn

from .api import create_app
from .config import Config


def main() -> None:
    logging.basicConfig(level=os.environ.get("MIRROR_LOG_LEVEL", "INFO"))
    config = Config.from_env(os.environ)
    uvicorn.run(create_app(config), host="0.0.0.0", port=config.port,
                access_log=False)


if __name__ == "__main__":
    main()
