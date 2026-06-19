"""Entry point invoked by lua/colab/proxy.lua as `python -m colab_nvim.cli ...`.

Emits newline-delimited JSON events on stdout that the Lua side parses.
Provisioning and authentication are delegated to googlecolab/google-colab-cli.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import sys
import time

from .official import OfficialColab
from .proxy import Proxy, ProxyState

LOG = logging.getLogger("colab_nvim")


def emit(event: str, **payload) -> None:
    sys.stdout.write(json.dumps({"event": event, **payload}) + "\n")
    sys.stdout.flush()


def _provider(args: argparse.Namespace) -> OfficialColab:
    return OfficialColab(
        command=args.colab_command,
        state_path=args.state_path,
        auth=args.auth,
    )


async def _login(args: argparse.Namespace) -> int:
    output = await _provider(args).login()
    print(output or "colab.nvim: authentication complete")
    return 0


def cmd_login(args: argparse.Namespace) -> int:
    return asyncio.run(_login(args))


async def _doctor(args: argparse.Namespace) -> int:
    """Validate real prerequisites without allocating a runtime."""
    failures = 0

    def check(label: str, ok: bool, detail: str = "") -> None:
        nonlocal failures
        mark = "✓" if ok else "✗"
        suffix = f" — {detail}" if detail else ""
        print(f"  {mark} {label}{suffix}")
        if not ok:
            failures += 1

    print("colab.nvim doctor:")

    provider = _provider(args)
    command_path = provider.command_path()
    check(
        "Official Colab CLI installed",
        command_path is not None,
        command_path or f"{provider.command} not found",
    )

    try:
        import colab_cli  # noqa: F401

        check("Official Colab Python package importable", True)
    except ImportError as exc:
        check("Official Colab Python package importable", False, str(exc))

    check(
        "Official session state directory writable",
        os.access(provider.state_path.parent, os.W_OK)
        if provider.state_path.parent.exists()
        else os.access(provider.state_path.parent.parent, os.W_OK),
        str(provider.state_path),
    )

    print(f"\n{failures} issue(s)." if failures else "\nAll checks passed.")
    return 0 if failures == 0 else 1


def cmd_doctor(args: argparse.Namespace) -> int:
    return asyncio.run(_doctor(args))


def _looks_stale(message: str) -> bool:
    """Heuristic: the server no longer knows this runtime, so stop 404s."""
    lowered = message.lower()
    return "not found" in lowered or "unassign" in lowered


async def _stop(args: argparse.Namespace) -> int:
    provider = _provider(args)
    if args.all:
        targets = [c.name for c in provider.list_local()]
        if not targets:
            print("colab.nvim: no local sessions to stop")
            return 0
    else:
        if not args.session:
            print("colab.nvim: --session NAME or --all is required")
            return 1
        targets = [args.session]

    failures = 0
    for name in targets:
        try:
            output = await provider.stop(name)
            print(output or f"colab.nvim: stopped {name}")
        except RuntimeError as exc:
            if _looks_stale(str(exc)):
                if provider.prune_local(name):
                    print(f"colab.nvim: pruned stale session {name} (runtime already gone)")
                else:
                    print(f"colab.nvim: {name} already gone")
            else:
                failures += 1
                print(f"colab.nvim: failed to stop {name}: {exc}")
    return 1 if failures else 0


def cmd_stop(args: argparse.Namespace) -> int:
    return asyncio.run(_stop(args))


async def _sessions(args: argparse.Namespace) -> int:
    provider = _provider(args)
    try:
        output = await provider.list_remote()
    except RuntimeError as exc:
        print(f"colab.nvim: {exc}")
        return 1
    print(output or "colab.nvim: no active sessions")
    return 0


def cmd_sessions(args: argparse.Namespace) -> int:
    return asyncio.run(_sessions(args))


async def _serve(args: argparse.Namespace) -> int:
    provider = _provider(args)
    session_name = args.session or f"nvim-{int(time.time())}"
    release_on_exit = False
    proxy = None
    try:
        if args.create:
            emit("log", message=f"allocating {args.variant} runtime via official CLI")
            try:
                connection = await provider.create(
                    session_name,
                    variant=args.variant,
                    accelerator=args.accelerator,
                )
            except RuntimeError as exc:
                if "TooManyAssignmentsError" not in str(exc):
                    raise
                local = provider.list_local()
                if len(local) != 1:
                    raise RuntimeError(
                        "Colab already has an active runtime, but it could not "
                        "be matched to exactly one local CLI session. Run "
                        "`colab sessions` and stop the stale runtime."
                    ) from exc
                connection = local[0]
                session_name = connection.name
                emit(
                    "log",
                    message=(
                        "Colab already has an active runtime; reusing session "
                        f"{session_name}"
                    ),
                )
            release_on_exit = True
        else:
            connection = provider.load(session_name)

        connection = await provider.refresh_connection(connection.endpoint)
        state = ProxyState(connection=connection)
        proxy = Proxy(provider, state, port=args.port)
        url = await proxy.start()
        release_on_exit = True
        emit(
            "ready",
            url=url,
            session=session_name,
            endpoint=connection.endpoint,
            variant=connection.variant,
            accelerator=connection.accelerator,
            ttl=connection.expires_in_seconds,
        )

        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop_event.set)

        try:
            await stop_event.wait()
        finally:
            if proxy is not None:
                await proxy.stop()
    finally:
        if release_on_exit:
            emit("log", message=f"releasing Colab session {session_name}")
            try:
                await provider.stop(session_name)
            except Exception as exc:  # noqa: BLE001
                emit("error", message=f"official CLI stop failed: {exc}")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    try:
        return asyncio.run(_serve(args))
    except Exception as exc:  # noqa: BLE001
        emit("error", message=str(exc))
        return 1


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("COLAB_NVIM_LOG", "INFO"),
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        stream=sys.stderr,
    )

    parser = argparse.ArgumentParser("colab-nvim")
    parser.add_argument(
        "--colab-command",
        default=os.environ.get("COLAB_NVIM_COLAB_COMMAND", "colab"),
    )
    parser.add_argument(
        "--state-path",
        default=os.environ.get(
            "COLAB_NVIM_STATE_PATH",
            os.path.expanduser("~/.config/colab-cli/sessions.json"),
        ),
    )
    parser.add_argument(
        "--auth",
        default=os.environ.get("COLAB_NVIM_AUTH", "oauth2"),
        choices=["oauth2", "adc"],
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_login = sub.add_parser("login", help="run OAuth flow")
    p_login.set_defaults(func=cmd_login)

    p_doctor = sub.add_parser("doctor", help="validate prerequisites without allocating a runtime")
    p_doctor.set_defaults(func=cmd_doctor)

    p_serve = sub.add_parser("serve", help="allocate runtime + start proxy")
    p_serve.add_argument("--session", default=None)
    p_serve.add_argument("--create", action="store_true")
    p_serve.add_argument("--variant", default="DEFAULT", choices=["DEFAULT", "GPU", "TPU", "default", "gpu", "tpu"])
    p_serve.add_argument("--accelerator", default=None)
    p_serve.add_argument("--port", type=int, default=0)
    p_serve.set_defaults(func=cmd_serve)

    p_stop = sub.add_parser("stop", help="stop a named session, or all local sessions")
    p_stop.add_argument("--session", default=None)
    p_stop.add_argument("--all", action="store_true", help="stop every local session")
    p_stop.set_defaults(func=cmd_stop)

    p_sessions = sub.add_parser("sessions", help="list active sessions (prunes stale records)")
    p_sessions.set_defaults(func=cmd_sessions)

    args = parser.parse_args()
    sys.exit(args.func(args))


if __name__ == "__main__":
    main()
