"""Unit tests for official CLI session integration."""

from __future__ import annotations

import asyncio
import json
import struct
import sys
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

from colab_nvim.official import OfficialColab
from colab_nvim.proxy import (
    _binary_message_to_text,
    _text_message_to_v1,
    _v1_message_to_text,
)


def test_load_official_session(tmp_path):
    state = tmp_path / "sessions.json"
    state.write_text(
        json.dumps(
            {
                "nvim": {
                    "token": "proxy-token",
                    "url": "https://runtime.example",
                    "endpoint": "m-s-example",
                    "variant": "GPU",
                    "accelerator": "T4",
                }
            }
        )
    )
    session = OfficialColab(state_path=state).load("nvim")
    assert session.endpoint == "m-s-example"
    assert session.token == "proxy-token"
    assert session.accelerator == "T4"


def test_create_gpu_uses_official_cli_arguments(tmp_path):
    provider = OfficialColab(state_path=tmp_path / "sessions.json")
    provider._run = AsyncMock()
    provider.load = lambda name: name

    result = asyncio.run(
        provider.create("nvim", variant="GPU", accelerator="L4")
    )

    assert result == "nvim"
    provider._run.assert_awaited_once_with(
        "new", "--session", "nvim", "--gpu", "L4"
    )


def test_binary_websocket_message_is_converted_for_molten():
    message = {
        "header": {"msg_type": "stream"},
        "parent_header": {},
        "metadata": {},
        "content": {"name": "stdout", "text": "hello\n"},
        "channel": "iopub",
    }
    payload = json.dumps(message).encode()
    buffer = b"\x00\x01"
    offsets = (12, 12 + len(payload))
    frame = struct.pack("!III", 2, *offsets) + payload + buffer

    converted = json.loads(_binary_message_to_text(frame))

    assert converted["content"]["text"] == "hello\n"
    assert converted["buffers"] == ["AAE="]


def test_molten_text_round_trips_through_v1_websocket_format():
    message = {
        "header": {"msg_type": "execute_request", "msg_id": "abc"},
        "parent_header": {},
        "metadata": {},
        "content": {"code": "print('hello')", "silent": False},
        "channel": "shell",
        "buffers": ["AAE="],
    }

    converted = json.loads(_v1_message_to_text(_text_message_to_v1(json.dumps(message))))

    assert converted["msg_type"] == "execute_request"
    assert converted["channel"] == "shell"
    assert converted["content"]["code"] == "print('hello')"
    assert converted["buffers"] == ["AAE="]


def run() -> int:
    failures = 0
    with tempfile.TemporaryDirectory() as directory:
        tests = [
            lambda: test_load_official_session(Path(directory)),
            lambda: test_create_gpu_uses_official_cli_arguments(Path(directory)),
            test_binary_websocket_message_is_converted_for_molten,
            test_molten_text_round_trips_through_v1_websocket_format,
        ]
        for fn in tests:
            try:
                fn()
                print(f"[ok] {fn.__name__}")
            except AssertionError as exc:
                print(f"[fail] {fn.__name__}: {exc}")
                failures += 1
    return failures


if __name__ == "__main__":
    sys.exit(run())
