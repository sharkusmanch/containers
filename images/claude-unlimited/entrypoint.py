"""Start the pool after proving access to its persistent Secret Service store."""

import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import tempfile
import time


LOGIN_COLLECTION = "/org/freedesktop/secrets/collection/login"
DBUS_CONFIG = Path(__file__).with_name("dbus.conf")


def wait_for(check, child, message):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline and child.poll() is None:
        if check():
            return
        time.sleep(0.1)
    raise RuntimeError(message)


def prove_keyring(env, keyring):
    def dbus(path, method, *args):
        return subprocess.run(
            ["gdbus", "call", "--session", "--timeout", "1", "--dest", "org.freedesktop.secrets",
             "--object-path", path, "--method", method, *args],
            env=env, capture_output=True, text=True, timeout=2,
        )

    def login_is_default():
        result = dbus(
            "/org/freedesktop/secrets", "org.freedesktop.Secret.Service.ReadAlias", "default",
        )
        return result.returncode == 0 and result.stdout.strip() == f"(objectpath '{LOGIN_COLLECTION}',)"

    wait_for(login_is_default, keyring, "Persistent login keyring is not the default Secret Service collection")
    locked = dbus(
        LOGIN_COLLECTION, "org.freedesktop.DBus.Properties.Get",
        "org.freedesktop.Secret.Collection", "Locked",
    )
    if locked.returncode != 0 or locked.stdout.strip() != "(<false>,)":
        raise RuntimeError("Persistent login keyring unlock was rejected")

    attributes = ["service", "org.claude-unlimited.container", "account", "startup-probe"]
    value = secrets.token_hex(16)

    def secret_tool(command, *options, input=None):
        return subprocess.run(
            ["secret-tool", command, *options, *attributes],
            input=input, env=env, capture_output=True, text=True, timeout=3,
        )

    stored = secret_tool("store", "--label", "Claude Unlimited startup probe", input=value)
    if stored.returncode != 0:
        raise RuntimeError("Secret Service startup write failed")
    try:
        read = secret_tool("lookup")
        if read.returncode != 0 or read.stdout.strip() != value:
            raise RuntimeError("Secret Service startup read failed")
    finally:
        cleared = secret_tool("clear")
        if cleared.returncode != 0:
            raise RuntimeError("Secret Service startup delete failed")


def run(data, tmp, password_file):
    def stop(signum, frame):
        raise SystemExit(0)

    os.umask(0o077)
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, stop)

    children = []
    app = None
    with tempfile.TemporaryDirectory(prefix="claude-unlimited-", dir=tmp) as runtime:
        socket = Path(runtime) / "bus"
        keyring_data = data / ".local" / "share"
        login_file = keyring_data / "keyrings" / "login.keyring"
        initialized = data / ".keyring-initialized"
        env = {
            **os.environ,
            "HOME": str(data),
            "XDG_DATA_HOME": str(keyring_data),
            "XDG_RUNTIME_DIR": runtime,
            "DBUS_SESSION_BUS_ADDRESS": f"unix:path={socket}",
            "GNOME_KEYRING_CONTROL": f"{runtime}/keyring",
        }
        try:
            if initialized.exists() and not login_file.is_file():
                raise RuntimeError("Persistent login keyring is missing from an initialized volume")
            with password_file.open("rb") as password:
                size = os.fstat(password.fileno()).st_size
                if not 0 < size < 8192:
                    raise RuntimeError("The keyring unlock file must contain between 1 and 8191 bytes")
                bus = subprocess.Popen(
                    ["dbus-daemon", f"--config-file={DBUS_CONFIG}", "--nofork",
                     f"--address={env['DBUS_SESSION_BUS_ADDRESS']}"],
                    env=env,
                )
                children.append(bus)
                wait_for(socket.is_socket, bus, "Private D-Bus session did not start")

                keyring = subprocess.Popen(
                    ["gnome-keyring-daemon", "--foreground", "--unlock", "--components=secrets",
                     f"--control-directory={env['GNOME_KEYRING_CONTROL']}"],
                    env=env, stdin=password, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                children.append(keyring)
            prove_keyring(env, keyring)
            if not login_file.is_file():
                raise RuntimeError("Secret Service did not persist its login keyring")
            initialized.touch(exist_ok=True)
            print("Persistent Secret Service keyring is ready", flush=True)

            app = subprocess.Popen(
                [sys.executable, "-c",
                 "from claude_unlimited.daemon import run_foreground; run_foreground()"],
                env=env,
            )
            children.append(app)
            while all(child.poll() is None for child in children):
                time.sleep(0.25)
            raise RuntimeError("A pool process exited")
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
            print(f"Claude Unlimited runtime: {error}", file=sys.stderr, flush=True)
            return 1
        finally:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            for child in reversed(children):
                if child.poll() is None:
                    child.send_signal(signal.SIGINT if child is app else signal.SIGTERM)
                try:
                    child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()


if __name__ == "__main__":
    sys.exit(run(Path("/data"), Path("/tmp"), Path("/run/claude-unlimited/keyring-password")))
