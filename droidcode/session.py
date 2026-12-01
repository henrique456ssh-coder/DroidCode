from __future__ import annotations

import fcntl
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from .config import private_dir
from .providers.base import Message, Usage

ID = re.compile(r"[0-9a-f]{32}")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def append_json(stream, record: dict) -> None:
    line = json.dumps(record, ensure_ascii=True, separators=(",", ":")).encode("ascii") + b"\n"
    remaining = memoryview(line)
    while remaining:
        written = os.write(stream.fileno(), remaining)
        remaining = remaining[written:]
    os.fsync(stream.fileno())


@dataclass
class Snapshot:
    messages: list[Message] = field(default_factory=list)
    summary: str = ""
    todos: list[dict] = field(default_factory=list)
    touched: list[str] = field(default_factory=list)
    usage: dict = field(default_factory=dict)
    model: str = ""


@dataclass(frozen=True)
class SessionInfo:
    id: str
    created: str
    root: str
    title: str


class Session:
    def __init__(self, path: Path, root: Path, *, create: bool, model: str = ""):
        self.path, self.root = path, root
        self.id = path.stem
        self.data = Snapshot()
        flags = os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW
        if create:
            flags |= os.O_CREAT | os.O_EXCL
        self.stream = os.fdopen(os.open(path, flags, 0o600), "a+b")
        try:
            try:
                fcntl.flock(self.stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise ValueError("Esta sessão está aberta em outro processo.") from error
            if create:
                self.record("session", root=str(root), model=model, time=now(), version=1)
            else:
                self._load()
                self.repair()
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        self.stream.close()

    def _load(self) -> None:
        self.stream.seek(0)
        header = self.stream.readline()
        if not header.endswith(b"\n"):
            raise ValueError("Cabeçalho da sessão ausente ou incompleto.")
        info = json.loads(header)
        if info.get("event") != "session" or info.get("version") != 1:
            raise ValueError("Formato de sessão inválido.")
        if info.get("root") != str(self.root):
            raise ValueError("A sessão pertence a outra raiz de projeto.")
        self._apply(info)
        while True:
            before = self.stream.tell()
            line = self.stream.readline()
            if not line:
                break
            if not line.endswith(b"\n"):
                self.stream.truncate(before)
                self.stream.flush()
                os.fsync(self.stream.fileno())
                break
            self._apply(json.loads(line))

    def _apply(self, record: dict) -> None:
        kind = record["event"]
        if kind == "message":
            self.data.messages.append(record["message"])
        elif kind == "compact":
            self.data.messages = record["messages"]
            self.data.summary = record["summary"]
        elif kind == "todos":
            self.data.todos = record["items"]
        elif kind == "touched":
            path = record["path"]
            if path not in self.data.touched:
                self.data.touched.append(path)
        elif kind in ("session", "model"):
            self.data.model = record.get("model", "")
        elif kind == "usage":
            totals = self.data.usage.setdefault(record["model"], {
                "input": 0, "output": 0, "usd": 0.0, "priced": 0, "estimated": 0, "requests": 0,
            })
            totals["input"] += record["input"]
            totals["output"] += record["output"]
            totals["requests"] += 1
            totals["estimated"] += record["estimated"]
            if record["usd"] is not None:
                totals["usd"] += record["usd"]
                totals["priced"] += 1

    def record(self, event: str, **values: Any) -> None:
        record = {"event": event, **values}
        try:
            append_json(self.stream, record)
            self._apply(record)
        except KeyboardInterrupt:
            if event != "session":
                self.data = Snapshot()
                self._load()
            raise

    def message(self, message: Message) -> None:
        self.record("message", message=message)

    def add_usage(self, model: str, usage: Usage, estimated: bool) -> None:
        self.record("usage", model=model, input=usage.input_tokens, output=usage.output_tokens,
                    usd=usage.usd, estimated=estimated)

    def repair(self) -> int:
        pending = {}
        for message in reversed(self.data.messages):
            if message.get("role") != "tool":
                if message.get("role") == "assistant":
                    pending = {call["id"]: call for call in message.get("tool_calls", [])}
                break
        if not pending:
            return 0
        for message in reversed(self.data.messages):
            if message.get("role") != "tool":
                break
            pending.pop(message.get("tool_call_id"), None)
        for call_id in pending:
            self.message({
                "role": "tool", "tool_call_id": call_id,
                "content": '{"ok":false,"kind":"interrupted","error":"Operação interrompida. '
                           'Verifique o estado antes de repetir."}',
            })
        return len(pending)


class SessionStore:
    def __init__(self, state_dir: Path):
        self.directory = state_dir / "sessions"

    def create(self, root: Path, model: str) -> Session:
        return Session(private_dir(self.directory) / f"{uuid4().hex}.jsonl", root, create=True, model=model)

    def open(self, id_: str, root: Path) -> Session:
        if not ID.fullmatch(id_):
            raise ValueError("ID de sessão inválido.")
        return Session(self.directory / f"{id_}.jsonl", root, create=False)

    def list(self, root: Path) -> list[SessionInfo]:
        result = []
        for path in self.directory.glob("*.jsonl"):
            if path.is_symlink() or not ID.fullmatch(path.stem):
                continue
            try:
                with path.open("rb") as source:
                    info = json.loads(source.readline())
                    if info.get("root") != str(root) or info.get("event") != "session":
                        continue
                    title = "(sem mensagem)"
                    for line in source:
                        if not line.endswith(b"\n"):
                            break
                        record = json.loads(line)
                        message = record.get("message") or {}
                        if message.get("role") == "user":
                            title = " ".join(message.get("content", "").split())[:100]
                            break
                result.append((path.stat().st_mtime, SessionInfo(path.stem, info["time"], str(root), title)))
            except (OSError, ValueError, KeyError):
                continue
        return [info for _, info in sorted(result, key=lambda value: value[0], reverse=True)]


class Audit:
    def __init__(self, state_dir: Path):
        self.directory = state_dir / "logs"

    def record(self, session_id: str, event: str, **fields: Any) -> None:
        date = now()
        path = private_dir(self.directory) / f"{date[:10]}.jsonl"
        fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "ab") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            append_json(stream, {"time": date, "session": session_id, "event": event, **fields})
