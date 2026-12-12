"""Read-only browser service. Expose it through the admin-authenticated ingress."""
import http.client
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

ASSETS = Path(__file__).with_name("web_ui")
GAMES_FILTERS = {"q", "list", "wishlist_store", "owned", "status", "platform", "format", "kind", "limit", "offset"}
MAX_RESPONSE_BYTES = 8 * 1024 * 1024

CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
       "object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def create_app(api_url: str, read_token: str, *, assets: Path = ASSETS) -> FastAPI:
    origin = urlsplit(api_url)
    if (origin.scheme not in {"http", "https"} or not origin.hostname or origin.username is not None
            or origin.password is not None or origin.path not in {"", "/"} or origin.query or origin.fragment):
        raise ValueError("GAMELIB_UI_API_URL must be an HTTP or HTTPS origin")
    if not read_token or not read_token.isascii() or any(not 33 <= ord(c) <= 126 for c in read_token):
        raise ValueError("GAMELIB_UI_READ_TOKEN must contain a single bearer token")
    transport = http.client.HTTPSConnection if origin.scheme == "https" else http.client.HTTPConnection
    port = origin.port
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None, redirect_slashes=False)

    @app.middleware("http")
    async def browser_headers(request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["Content-Security-Policy"] = CSP
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    def read(request: Request, path: str, allowed_keys=()):
        if any(key not in allowed_keys for key in request.query_params):
            raise HTTPException(400, "Unsupported query parameter")
        if request.query_params:
            path += "?" + urlencode(request.query_params.multi_items())
        conn = transport(origin.hostname, port, timeout=15)
        try:
            # http.client connects directly and does not follow redirects or read proxy settings.
            conn.request("GET", path, headers={"Authorization": "Bearer " + read_token, "Accept": "application/json"})
            upstream = conn.getresponse()
            if upstream.status == 404:
                raise HTTPException(404, "Game not found")
            if upstream.status in {400, 422}:
                raise HTTPException(upstream.status, "Invalid library query")
            if upstream.status in {429, 503}:
                raise HTTPException(503, "Game Library temporarily unavailable")
            if upstream.status != 200 or upstream.headers.get_content_type() != "application/json":
                raise HTTPException(502, "Unexpected Game Library response")
            body = upstream.read(MAX_RESPONSE_BYTES + 1)
            if len(body) > MAX_RESPONSE_BYTES:
                raise HTTPException(502, "Game Library response too large")
            data = json.loads(body)
            if not isinstance(data, dict):
                raise ValueError("Expected a JSON object")
            return JSONResponse(data)
        except (http.client.HTTPException, OSError, ValueError, RecursionError):
            raise HTTPException(502, "Could not read Game Library") from None
        finally:
            conn.close()

    @app.get("/healthz")
    def health():
        return {"status": "ok"}

    @app.get("/ui")
    def ui_root():
        return RedirectResponse("/ui/")

    @app.get("/favicon.ico")
    def icon():
        return FileResponse(assets / "favicon.svg", media_type="image/svg+xml")

    @app.get("/ui/data/games")
    def games(request: Request):
        return read(request, "/v1/games", GAMES_FILTERS)

    @app.get("/ui/data/games/{game_id}")
    def game(game_id: str, request: Request):
        if (len(game_id) > 19 or not game_id.isascii() or not game_id.isdigit()
                or not 0 < int(game_id) <= 2**63 - 1):
            raise HTTPException(404, "Game not found")
        return read(request, f"/v1/games/{game_id}")

    @app.get("/ui/data/sources")
    def sources(request: Request):
        return read(request, "/v1/sources")

    app.mount("/ui", StaticFiles(directory=assets, html=True), name="browser")
    return app


class HealthHandler(BaseHTTPRequestHandler):
    """Answers GET /healthz by asking the browser process, and nothing else.

    Uptime probers may reach this listener but not the browser port, so it must never relay
    any other path, forward the upstream's body or headers, or connect anywhere but loopback.
    """

    timeout = 5  # per-connection socket timeout
    # Probers accept only HTTP/1.1 or 2 status lines. Every reply still closes the connection
    # (one request per connection), so an unread body or a pipelined request is never parsed.
    protocol_version = "HTTP/1.1"
    server_version = "gamelib-health"
    sys_version = ""

    def version_string(self):
        return self.server_version

    def log_message(self, format, *args):
        pass

    def _reply(self, status, body=b""):
        self.send_response(status)
        if body:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")  # also sets close_connection
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def send_error(self, code, message=None, explain=None):
        """The std-lib error reply (it sends Connection: close and Content-Length), always closing.

        Every error reply is a full HTTP/1.1 reply on every Python version. Older std-lib releases
        leave request_version at "HTTP/0.9" when the line's version is unreadable (or the line is
        a two-word non-GET), and would answer with a bare body: answer in HTTP/1.1 instead, as
        newer releases do. Only a well-formed `GET <path>` HTTP/0.9 line gets no answer, in
        parse_request.
        """
        self.close_connection = True
        if self.request_version == "HTTP/0.9":
            self.request_version = self.protocol_version
        super().send_error(code, message, explain)

    def handle_expect_100(self):
        return True  # no interim "100 Continue": the final status is the only response

    def parse_request(self):
        if not super().parse_request():
            return False
        if self.request_version == "HTTP/0.9":
            # No status line can be sent in HTTP/0.9: close without an answer, never relay.
            self.close_connection = True
            return False
        if self.command != "GET":
            self._reply(405)
            return False
        return True

    def do_GET(self):
        # The raw target: parse_request turns a leading "//" into "/" (gh-87389).
        if self.requestline.split()[1:2] != ["/healthz"]:
            self._reply(404)
            return
        healthy = False
        conn = http.client.HTTPConnection("127.0.0.1", self.server.upstream_port, timeout=self.server.upstream_timeout)
        try:
            conn.request("GET", "/healthz")
            healthy = conn.getresponse().status == 200
        except Exception:
            healthy = False
        finally:
            conn.close()
        if healthy:
            self._reply(200, b'{"status":"ok"}')
        else:
            self._reply(503, b'{"status":"unavailable"}')


def serve_health(*, upstream_port: int = 8081, port: int = 8082, host: str = "0.0.0.0",
                 timeout: float = 3.0) -> ThreadingHTTPServer:
    """Bind the health-only listener now (a bind failure raises) and serve it in a daemon thread."""
    server = ThreadingHTTPServer((host, port), HealthHandler)
    server.daemon_threads = True
    server.upstream_port = upstream_port
    server.upstream_timeout = timeout
    threading.Thread(target=server.serve_forever, name="health-listener", daemon=True).start()
    return server


def main():
    import uvicorn

    app = create_app(os.environ.get("GAMELIB_UI_API_URL", ""), os.environ.get("GAMELIB_UI_READ_TOKEN", ""))
    serve_health()
    uvicorn.run(app, host="0.0.0.0", port=8081)


if __name__ == "__main__":
    main()
