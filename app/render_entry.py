"""Cross-platform Render container launcher staging /etc/secrets/.env before dropping root privileges."""

import argparse
import os
from pathlib import Path
import sys
import tempfile

try:
    import pwd
except ImportError:  # Windows local dev / tests
    pwd = None  # type: ignore[assignment]

DEFAULT_RENDER_SECRET = Path("/etc/secrets/.env")


def stage_secret_env(
    source: Path = DEFAULT_RENDER_SECRET,
    dest: Path | None = None,
    uid: int | None = None,
    gid: int | None = None,
) -> Path | None:
    """Copy root-owned Render Secret File into an app-readable 0600 file before writing bytes."""
    if not source.is_file():
        return None
    data = source.read_bytes()
    target = dest if dest is not None else (Path(tempfile.mkdtemp(prefix="render-secrets-")) / ".env")
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_symlink():
        target.unlink()

    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
    fd = os.open(str(target), flags, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    try:
        os.chmod(target.parent, 0o700)
        os.chmod(target, 0o600)
    except OSError:
        pass
    if uid is not None and gid is not None and hasattr(os, "chown"):
        os.chown(target.parent, uid, gid)
        os.chown(target, uid, gid)
    return target


def build_uvicorn_args(host: str | None = None, port: str | None = None) -> list[str]:
    """Build Uvicorn CLI arguments enforcing 0.0.0.0 binding under hosted PORT/RENDER envs."""
    raw_port = (port or os.environ.get("PORT", "") or os.environ.get("APP_PORT", "") or "8000").strip()
    port_num = int(raw_port)
    is_hosted = bool(os.environ.get("PORT") or os.environ.get("RENDER"))
    raw_host = (host or os.environ.get("APP_HOST", "")).strip()
    if host is not None:
        bind_host = host.strip()
    elif is_hosted and raw_host in {"", "127.0.0.1", "localhost"}:
        bind_host = "0.0.0.0"
    else:
        bind_host = raw_host or "0.0.0.0"
    return [
        "app.main:app",
        "--host",
        bind_host,
        "--port",
        str(port_num),
        "--proxy-headers",
        "--forwarded-allow-ips",
        "*",
    ]


def build_worker_args(*, full_rotation: bool = False, watch: bool = False) -> list[str]:
    """Build `python -m` arguments for standalone worker or Render Cron runs."""
    args = ["app.search_worker", "--watch" if watch else "--once"]
    if full_rotation:
        args.append("--full-rotation")
    return args


def _resolve_unprivileged_user(username: str = "appuser") -> tuple[int, int, str]:
    pw = pwd.getpwnam(username)
    return pw.pw_uid, pw.pw_gid, pw.pw_dir


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render container launcher for web service or Cron worker.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--worker-once", action="store_true", help="Run a single app.search_worker pass and exit.")
    mode.add_argument("--worker-watch", action="store_true", help="Run continuous 24/7 app.search_worker loop.")
    parser.add_argument("--full-rotation", action="store_true", help="Sweep all city x category pairs in worker mode.")
    args = parser.parse_args(argv)

    is_root = pwd is not None and hasattr(os, "geteuid") and os.geteuid() == 0
    unpriv: tuple[int, int, str] | None = None
    if is_root:
        try:
            unpriv = _resolve_unprivileged_user("appuser")
        except KeyError as exc:
            raise SystemExit("Refusing to run container as root: missing appuser account.") from exc

    uid = unpriv[0] if unpriv else None
    gid = unpriv[1] if unpriv else None
    current_env_file = os.environ.get("ENV_FILE", "").strip()
    secret_src = Path(current_env_file) if current_env_file.startswith("/etc/secrets") else DEFAULT_RENDER_SECRET

    if is_root or not current_env_file:
        staged = stage_secret_env(secret_src, uid=uid, gid=gid)
        if staged is not None:
            os.environ["ENV_FILE"] = str(staged)

    if unpriv is not None and hasattr(os, "setgid") and hasattr(os, "setuid"):
        uid_val, gid_val, home_dir = unpriv
        if hasattr(os, "initgroups"):
            os.initgroups("appuser", gid_val)
        os.setgid(gid_val)
        os.setuid(uid_val)
        os.environ["HOME"] = home_dir

    if args.worker_once or args.worker_watch:
        worker_mod_args = build_worker_args(
            full_rotation=bool(args.full_rotation),
            watch=bool(args.worker_watch),
        )
        os.execvp(sys.executable, [sys.executable, "-m", *worker_mod_args])

    uv_args = build_uvicorn_args()
    os.execvp(sys.executable, [sys.executable, "-m", "uvicorn", *uv_args])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
