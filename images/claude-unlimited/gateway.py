"""Serve only the shared pool's authenticated Claude inference routes."""

import hmac
import http.client
import json
import ssl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MAX_BODY = 32 * 1024 * 1024
AUTH_DIR = Path("/run/claude-unlimited/callers")
SCHEDULED_AUTH_DIR = Path("/run/claude-unlimited/scheduled-callers")
TLS_DIR = Path("/run/claude-unlimited/tls")
ROUTES = {
    path + query
    for path in ("/v1/messages", "/v1/messages/count_tokens")
    for query in ("", "?beta=true")
}
REQUEST_HEADERS = {
    "accept",
    "anthropic-beta",
    "anthropic-version",
    "content-type",
    "user-agent",
    "x-claude-code-session-id",
    "x-claude-code-agent-id",
    "x-claude-code-parent-agent-id",
}
RESPONSE_HEADERS = {
    "content-length",
    "content-type",
    "retry-after",
    "request-id",
    "x-request-id",
}


def caller_tokens(directory):
    if not directory.exists():
        return []
    # Projected Kubernetes Secrets also contain hidden atomic-writer links.
    return [
        token
        for item in directory.iterdir()
        if not item.name.startswith(".") and item.is_file()
        and (token := item.read_bytes().strip())
    ]


def daemon_bearer(port):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        connection.request("GET", "/api/placeholder-token")
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError("pool token unavailable")
        token = json.loads(response.read(4097))["token"]
        if not isinstance(token, str) or not token or not token.isascii() or not all(
            char.isalnum() or char in "_-" for char in token
        ):
            raise ValueError("invalid pool token")
        return "Bearer " + token
    finally:
        connection.close()


def inference_handler(tokens_directory, upstream_port=4317, scheduled_directory=SCHEDULED_AUTH_DIR):
    class Gateway(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 30

        def log_message(self, *_):
            # Do not log request targets, bodies, headers, or credentials.
            pass

        def error(self, status, kind, message):
            body = json.dumps({"type": "error", "error": {"type": kind, "message": message}}).encode()
            self.close_connection = True
            self.send_response(status)
            self.send_header("Connection", "close")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.requestline.split()[1] != "/healthz":
                return self.error(404, "not_found_error", "Unknown inference route.")
            try:
                if not (caller_tokens(tokens_directory) or caller_tokens(scheduled_directory)):
                    raise ValueError("no authorized callers")
                daemon_bearer(upstream_port)
            except (OSError, ValueError, KeyError, http.client.HTTPException):
                return self.error(503, "api_error", "Inference pool is unavailable.")
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self):
            # BaseHTTPRequestHandler normalizes a leading double slash on self.path.
            if self.requestline.split()[1] not in ROUTES:
                return self.error(404, "not_found_error", "Unknown inference route.")

            values = self.headers.get_all("Authorization", [])
            if len(values) != 1 or not values[0].startswith("Bearer "):
                return self.error(401, "authentication_error", "Invalid inference credential.")
            presented = values[0].removeprefix("Bearer ").encode("latin-1")
            try:
                scheduled = any(hmac.compare_digest(presented, token) for token in caller_tokens(scheduled_directory))
                general = any(hmac.compare_digest(presented, token) for token in caller_tokens(tokens_directory))
            except OSError:
                return self.error(503, "api_error", "Inference pool is unavailable.")
            if scheduled == general:  # Unknown or ambiguous credential.
                return self.error(401, "authentication_error", "Invalid inference credential.")

            lengths = self.headers.get_all("Content-Length", [])
            if (
                self.headers.get_all("Transfer-Encoding") or len(lengths) != 1
                or not lengths[0].isascii() or not lengths[0].isdigit()
            ):
                return self.error(400, "invalid_request_error", "A single request length is required.")
            if len(lengths[0]) > 8 or int(lengths[0]) > MAX_BODY:
                return self.error(413, "invalid_request_error", "Inference request is too large.")
            if self.headers.get_all("Content-Encoding", []) not in ([], ["identity"]):
                return self.error(415, "invalid_request_error", "Unsupported content encoding.")
            try:
                body = self.rfile.read(int(lengths[0]))
            except OSError:
                return self.error(400, "invalid_request_error", "Incomplete inference request.")
            if len(body) != int(lengths[0]):
                return self.error(400, "invalid_request_error", "Incomplete inference request.")

            # The daemon emits its own SSE keepalives during long model requests.
            connection = http.client.HTTPConnection("127.0.0.1", upstream_port, timeout=180)
            try:
                headers = {
                    name.lower(): value for name, value in self.headers.items()
                    if name.lower() in REQUEST_HEADERS
                }
                if scheduled:
                    headers["X-CU-ChatGPT-Only"] = "1"
                headers["Authorization"] = daemon_bearer(upstream_port)
                connection.request("POST", self.path, body=body, headers=headers)
                response = connection.getresponse()
            except (OSError, ValueError, KeyError, http.client.HTTPException):
                connection.close()
                return self.error(502, "api_error", "Inference pool is unavailable.")
            try:
                self.close_connection = True
                self.send_response(response.status)
                self.send_header("Connection", "close")
                for name, value in response.getheaders():
                    if name.lower() in RESPONSE_HEADERS or name.lower().startswith("anthropic-ratelimit-"):
                        self.send_header(name, value)
                self.end_headers()
                while chunk := response.read1(65536):
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except (OSError, http.client.HTTPException):
                # Close the incomplete stream. Replaying it could repeat work.
                pass
            finally:
                connection.close()

    return Gateway


def main():
    server = ThreadingHTTPServer(("0.0.0.0", 8443), inference_handler(AUTH_DIR))
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain(TLS_DIR / "tls.crt", TLS_DIR / "tls.key")
    server.socket = tls.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
    server.serve_forever()


if __name__ == "__main__":
    main()
