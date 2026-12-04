import os

import uvicorn

from .api import create_app
from .config import Settings

settings = Settings.from_env(os.environ)
uvicorn.run(create_app(settings), host="0.0.0.0", port=settings.port)
