"""Standalone admin portal entry point.

Usage:
    python -m mochi.admin              # uses ADMIN_PORT/ADMIN_BIND from .env
    python -m mochi.admin --port 9090  # override port
"""

import argparse
import asyncio
import logging
import sys
import webbrowser


def _admin_log_url(host: str, port: int) -> str:
    """Return the credential-free URL that is safe to write to logs."""
    return f"http://{host}:{port}"


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-5s %(name)s - %(message)s",
        datefmt="%H:%M:%S",
    )
    log = logging.getLogger("mochi.admin")

    # Warn if not running inside a virtual environment
    if sys.prefix == sys.base_prefix:
        log.warning(
            "Not running inside a virtual environment. "
            "Bot subprocess may fail due to missing packages. "
            "Run setup.bat / setup.sh to create and use a venv."
        )

    try:
        import fastapi  # noqa: F401
        import uvicorn
    except ImportError:
        log.critical("Admin portal requires: pip install fastapi uvicorn")
        sys.exit(1)

    from mochi.config import ADMIN_PORT, ADMIN_BIND, ADMIN_TOKEN
    from mochi.db import init_db
    from mochi.admin.admin_crypto import CryptoError, init_crypto

    parser = argparse.ArgumentParser(description="MochiBot Admin Portal")
    parser.add_argument("--port", type=int, default=ADMIN_PORT)
    parser.add_argument("--bind", type=str, default=ADMIN_BIND)
    parser.add_argument("--no-browser", action="store_true",
                        help="Don't auto-open browser on startup")
    args = parser.parse_args()

    init_db()
    try:
        init_crypto()
    except CryptoError as exc:
        log.critical("Encryption initialization failed: %s", exc)
        sys.exit(1)

    _LOCALHOST = {"127.0.0.1", "localhost", "::1"}

    if args.bind not in _LOCALHOST:
        if ADMIN_TOKEN:
            log.warning(
                "=" * 60 + "\n"
                "  Binding to %s (network-accessible)\n"
                "  Remote access requires the configured ADMIN_TOKEN.\n"
                "  Consider using an SSH tunnel instead:\n"
                "    ssh -L %d:127.0.0.1:%d user@this-server\n" +
                "=" * 60, args.bind, args.port, args.port
            )
        else:
            log.warning(
                "=" * 60 + "\n"
                "  Binding to %s without ADMIN_TOKEN.\n"
                "  Non-localhost requests will be rejected (HTTP 403).\n"
                "  Set ADMIN_TOKEN in .env for remote access, or use an SSH tunnel:\n"
                "    ssh -L %d:127.0.0.1:%d user@this-server\n" +
                "=" * 60, args.bind, args.port, args.port
            )

    from mochi.admin.admin_server import app

    # For local browser, use localhost even when binding to 0.0.0.0
    browser_host = "127.0.0.1" if args.bind in {"0.0.0.0", "::"} else args.bind
    url = _admin_log_url(browser_host, args.port)
    log.info("Admin portal: %s", url)

    if not args.no_browser:
        webbrowser.open(url)

    config = uvicorn.Config(app, host=args.bind, port=args.port, log_level="info")
    server = uvicorn.Server(config)
    # Disable BOTH of uvicorn's signal mechanisms:
    #   1. install_signal_handlers (legacy path)
    #   2. capture_signals (new context manager that records signals during
    #      serve() and re-raises them via signal.raise_signal() on exit)
    # Without (2), CTRL_BREAK_EVENT leaking from a bot subprocess kills
    # admin even if its handler is SIG_IGN, because uvicorn captures the
    # signal and re-raises it after serve returns.
    import contextlib as _ctx
    server.install_signal_handlers = lambda: None
    server.capture_signals = lambda: _ctx.nullcontext()

    try:
        asyncio.run(server.serve())
    except OSError as e:
        if "address" in str(e).lower() or getattr(e, "errno", 0) in (98, 10048):
            log.error(
                "端口 %d 被其他程序占用。"
                "请关闭该程序，或在 .env 中设置 ADMIN_PORT=其他端口号",
                args.port,
            )
            sys.exit(1)
        raise


if __name__ == "__main__":
    main()
