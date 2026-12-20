from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from mirror.auth import require
from mirror.config import Config


def make_client():
    app = FastAPI()
    app.state.config = Config.from_env(
        {"MIRROR_TOKENS": "apollo:publish+read=aaa,ally-x20:read=bbb"})

    @app.get("/pub")
    def pub(info=Depends(require("publish"))):
        return {"host": info.host}

    return TestClient(app)


def test_auth_401_403():
    c = make_client()
    assert c.get("/pub").status_code == 401
    assert c.get("/pub", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert c.get("/pub", headers={"Authorization": "Basic aaa"}).status_code == 401
    r = c.get("/pub", headers={"Authorization": "Bearer bbb"})
    assert r.status_code == 403
    r = c.get("/pub", headers={"Authorization": "Bearer aaa"})
    assert r.status_code == 200 and r.json() == {"host": "apollo"}
