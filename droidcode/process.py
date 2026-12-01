from __future__ import annotations

import os
import re
import selectors
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

OUTPUT_LIMIT = 30_000
MARKER = "[...truncado, use offset/limit]"
PASSWORD_PROMPT = re.compile(
    rb"(?i)(?:password (?:for|of) [^\r\n]{1,200}:|"
    rb"(?:password|passphrase|senha|pin)(?: for [^\r\n]{1,200})?\s*:|"
    rb"\[sudo\][^\r\n]{0,200}:)\s*$"
)


def clip(text: str, limit: int = OUTPUT_LIMIT, *, tail: bool = False) -> str:
    if len(text) <= limit:
        return text
    budget = max(0, limit - len(MARKER) - 2)
    if not budget:
        return MARKER[:limit]
    if tail:
        head = budget // 2
        return text[:head] + "\n" + MARKER + "\n" + text[-(budget - head):]
    return text[:budget] + "\n" + MARKER


class OutputBuffer:
    def __init__(self, max_bytes: int):
        self.half = max_bytes // 2
        self.head = bytearray()
        self.tail = bytearray()
        self.dropped = False

    def append(self, chunk: bytes) -> None:
        room = self.half - len(self.head)
        self.head.extend(chunk[:room])
        self.tail.extend(chunk[room:])
        excess = len(self.tail) - self.half
        if excess > 0:
            del self.tail[:excess]
            self.dropped = True

    def text(self) -> str:
        middle = f"\n{MARKER}\n".encode() if self.dropped else b""
        return (self.head + middle + self.tail).decode("utf-8", errors="replace")


@dataclass
class ProcessResult:
    stdout: str
    stderr: str
    exit_code: int
    timed_out: bool
    password_prompt: bool
    seconds: float

    def as_dict(self) -> dict:
        return {
            "stdout": self.stdout,
            "stderr": self.stderr,
            "exit_code": self.exit_code,
            "timed_out": self.timed_out,
            "password_prompt": self.password_prompt,
            "seconds": round(self.seconds, 3),
        }


def subprocess_env() -> dict[str, str]:
    keys = {
        "BASH_ENV", "ENV", "PYTHONSTARTUP", "GIT_ASKPASS", "SSH_ASKPASS",
        "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
        "GIT_EXTERNAL_DIFF", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT",
        "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_CONFIG",
        "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM", "GIT_PAGER",
    }
    result = {key: value for key, value in os.environ.items()
              if key not in keys and not key.startswith(("DROIDCODE_", "BASH_FUNC_"))
              and not key.upper().endswith(("_API_KEY", "_TOKEN", "_SECRET", "_PASSWORD"))}
    result.update(GIT_TERMINAL_PROMPT="0", SSH_ASKPASS_REQUIRE="never", CI="1")
    return result


def stop_group(process: subprocess.Popen) -> None:
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    # Also kill descendants that hold pipes open after the group leader exits.
    try:
        process.wait(timeout=0.25)
    except subprocess.TimeoutExpired:
        pass
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def run_process(argv: list[str], cwd: Path, timeout: int) -> ProcessResult:
    start = time.monotonic()
    deadline = start + timeout
    buffers = [OutputBuffer(11_000), OutputBuffer(4_000)]
    ends = [b"", b""]
    timed_out = False
    password = False
    with subprocess.Popen(argv, cwd=cwd, env=subprocess_env(), stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          start_new_session=True) as process:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ, 0)
                selector.register(process.stderr, selectors.EVENT_READ, 1)
                while selector.get_map() or process.poll() is None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        timed_out = True
                        stop_group(process)
                        break
                    for key, _ in selector.select(min(remaining, 0.15)):
                        data = os.read(key.fd, 8192)
                        if not data:
                            selector.unregister(key.fileobj)
                            continue
                        index = key.data
                        buffers[index].append(data)
                        ends[index] = (ends[index] + data)[-512:]
                        if PASSWORD_PROMPT.search(ends[index]):
                            password = True
                    if password:
                        stop_group(process)
                        break
                if timed_out or password:
                    for key in list(selector.get_map().values()):
                        os.set_blocking(key.fd, False)
                        for _ in range(8):
                            try:
                                data = os.read(key.fd, 8192)
                            except BlockingIOError:
                                break
                            if not data:
                                break
                            buffers[key.data].append(data)
            exit_code = process.wait()
        except BaseException:
            stop_group(process)
            raise
    return ProcessResult(buffers[0].text(), buffers[1].text(), exit_code,
                         timed_out, password, time.monotonic() - start)
