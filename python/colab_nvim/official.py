"""Integration with the official google-colab-cli package."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass
class ConnectionInfo:
    name: str
    endpoint: str
    url: str
    token: str
    expires_in_seconds: int
    variant: str = "DEFAULT"
    accelerator: str = "NONE"


class OfficialColab:
    def __init__(
        self,
        *,
        command: str = "colab",
        state_path: str | os.PathLike[str] | None = None,
        auth: str = "oauth2",
    ):
        self.command = command
        self.state_path = Path(
            state_path or "~/.config/colab-cli/sessions.json"
        ).expanduser()
        self.auth = auth

    def command_path(self) -> str | None:
        found = shutil.which(self.command)
        if found:
            return found
        sibling = Path(sys.executable).with_name(self.command)
        return str(sibling) if sibling.is_file() else None

    def _base_command(self) -> list[str]:
        executable = self.command_path() or self.command
        return [
            executable,
            f"--auth={self.auth}",
            "--config",
            str(self.state_path),
        ]

    async def _run(self, *args: str) -> subprocess.CompletedProcess[str]:
        def run() -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [*self._base_command(), *args],
                text=True,
                capture_output=True,
                check=False,
            )

        result = await asyncio.to_thread(run)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()
            raise RuntimeError(
                f"{self.command} {' '.join(args)} failed ({result.returncode}): "
                f"{detail or 'no output'}"
            )
        return result

    def load(self, name: str) -> ConnectionInfo:
        data = self._load_state()
        raw = data.get(name)
        if raw is None:
            available = ", ".join(sorted(data)) or "none"
            raise RuntimeError(
                f"Colab session {name!r} not found; available sessions: {available}"
            )
        return self._connection_from_state(name, raw)

    def list_local(self) -> list[ConnectionInfo]:
        return [
            self._connection_from_state(name, raw)
            for name, raw in self._load_state().items()
        ]

    def _load_state(self) -> dict:
        try:
            return json.loads(self.state_path.read_text())
        except FileNotFoundError as exc:
            raise RuntimeError(
                f"official Colab CLI state not found at {self.state_path}"
            ) from exc
        except (json.JSONDecodeError, OSError) as exc:
            raise RuntimeError(
                f"cannot read official Colab CLI state at {self.state_path}: {exc}"
            ) from exc

    @staticmethod
    def _connection_from_state(name: str, raw: dict) -> ConnectionInfo:
        return ConnectionInfo(
            name=name,
            endpoint=raw["endpoint"],
            url=raw["url"],
            token=raw["token"],
            expires_in_seconds=3600,
            variant=raw.get("variant", "DEFAULT"),
            accelerator=raw.get("accelerator", "NONE"),
        )

    async def create(
        self,
        name: str,
        *,
        variant: str = "DEFAULT",
        accelerator: str | None = None,
    ) -> ConnectionInfo:
        args = ["new", "--session", name]
        variant = variant.upper()
        if variant == "GPU":
            args.extend(["--gpu", accelerator or "T4"])
        elif variant == "TPU":
            args.extend(["--tpu", (accelerator or "v5e1").lower()])
        elif variant != "DEFAULT":
            raise ValueError(f"unsupported Colab variant: {variant}")

        await self._run(*args)
        return self.load(name)

    async def stop(self, name: str) -> str:
        result = await self._run("stop", "--session", name)
        return (result.stdout or "").strip()

    async def list_remote(self) -> str:
        """Official `colab sessions` output (also prunes stale local records)."""
        result = await self._run("sessions")
        return (result.stdout or "").strip()

    def prune_local(self, name: str) -> bool:
        """Drop a session from the local state file without touching the server.

        Used when the server reports the runtime is already gone, so the stop
        request fails but the stale local record should still be removed.
        """
        try:
            data = json.loads(self.state_path.read_text())
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return False
        if name not in data:
            return False
        del data[name]
        self.state_path.write_text(json.dumps(data, indent=2))
        return True

    async def login(self) -> str:
        result = await self._run("whoami")
        return result.stdout.strip()

    async def refresh_connection(self, endpoint: str) -> ConnectionInfo:
        """Fetch a fresh runtime proxy token through the official CLI package."""

        def refresh() -> ConnectionInfo:
            try:
                from colab_cli.auth import AuthProvider, get_credentials
                from colab_cli.client import Client, Prod
            except ImportError as exc:
                raise RuntimeError(
                    "google-colab-cli is not installed in the bridge environment; "
                    "run `uv sync` in the colab.nvim checkout"
                ) from exc

            provider = AuthProvider(self.auth)
            session = get_credentials(provider=provider)
            assignments = Client(Prod(), session).list_assignments()
            assignment = next(
                (item for item in assignments if item.endpoint == endpoint),
                None,
            )
            if assignment is None:
                raise RuntimeError(
                    f"Colab runtime {endpoint} is no longer assigned to this account"
                )
            proxy = assignment.runtime_proxy_info
            if proxy is None:
                raise RuntimeError(
                    f"Colab runtime {endpoint} returned no runtime proxy information"
                )

            name = self._name_for_endpoint(endpoint)
            variant = getattr(assignment.variant, "name", str(assignment.variant))
            accelerator = getattr(
                assignment.accelerator, "value", str(assignment.accelerator)
            )
            return ConnectionInfo(
                name=name,
                endpoint=endpoint,
                url=proxy.url,
                token=proxy.token,
                expires_in_seconds=proxy.token_expires_in_seconds,
                variant=variant,
                accelerator=accelerator,
            )

        return await asyncio.to_thread(refresh)

    def _name_for_endpoint(self, endpoint: str) -> str:
        try:
            data = json.loads(self.state_path.read_text())
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return endpoint
        for name, raw in data.items():
            if raw.get("endpoint") == endpoint:
                return name
        return endpoint
