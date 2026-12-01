from __future__ import annotations

import difflib
import fcntl
import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from ..config import is_shared, private_dir
from ..permissions import Action
from ..process import clip
from .base import Prepared, Tool, ToolError, array, boolean, integer, obj, string

PATH = string(minLength=1, maxLength=4096, description="Caminho relativo à raiz do projeto.")
MAX_FILE = 8 * 1024 * 1024
CONTENT = string(maxLength=MAX_FILE)
EDIT = obj(old_string=string(minLength=1, maxLength=MAX_FILE),
           new_string=CONTENT, replace_all=boolean())


@dataclass(frozen=True)
class Snapshot:
    text: str
    signature: tuple[int, ...] | None


def signature(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)


def open_text(path: str | Path, parent_fd: int | None = None):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise ToolError("O caminho precisa apontar para um arquivo regular.")
        return os.fdopen(descriptor, "rb"), info
    except BaseException:
        os.close(descriptor)
        raise


def snapshot(path: str | Path, parent_fd: int | None = None) -> Snapshot:
    try:
        source, info = open_text(path, parent_fd)
    except FileNotFoundError:
        return Snapshot("", None)
    with source:
        data = source.read(MAX_FILE + 1)
        if signature(os.fstat(source.fileno())) != signature(info):
            raise ToolError("Conflito: o arquivo mudou durante a leitura.")
    if len(data) > MAX_FILE:
        raise ToolError("A edição suporta arquivos de até 8 MiB.")
    if b"\0" in data:
        raise ToolError("Arquivo binário. A edição requer texto UTF-8.")
    return Snapshot(data.decode("utf-8"), signature(info))


def apply_edit(text: str, edit: dict) -> str:
    old, new = edit["old_string"], edit["new_string"]
    matches = text.count(old)
    if matches == 0:
        raise ToolError("Conflito: old_string não foi encontrada. Releia o arquivo.")
    if not edit["replace_all"]:
        if matches != 1:
            raise ToolError(f"Conflito: old_string tem {matches} ocorrências. Use mais contexto.")
        first = text.find(old)
        if text.find(old, first + 1) >= 0:
            raise ToolError("Conflito: old_string tem ocorrências sobrepostas. Use mais contexto.")
    return text.replace(old, new, -1 if edit["replace_all"] else 1)


def make_diff(previous: str, updated: str, label: str, existed: bool) -> str:
    pieces = difflib.unified_diff(previous.splitlines(keepends=True),
                                  updated.splitlines(keepends=True),
                                  fromfile=f"a/{label}" if existed else "/dev/null",
                                  tofile=f"b/{label}")
    lines = []
    length = 0
    for line in pieces:
        if not line.endswith("\n"):
            line += "\n\\ No newline at end of file\n"
        lines.append(line)
        length += len(line)
        if length > 30_000:
            break
    return clip("".join(lines))


def replace_checked(path: Path, previous: Snapshot, data: bytes, mode: int) -> None:
    parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    temporary = f".droidcode-{uuid4().hex}"
    try:
        if path.resolve() != path or snapshot(path.name, parent_fd) != previous:
            raise ToolError("Conflito: o arquivo ou diretório mudou antes da gravação.")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        descriptor = os.open(temporary, flags, 0o600, dir_fd=parent_fd)
        with os.fdopen(descriptor, "wb") as output:
            if not is_shared(path):
                os.fchmod(output.fileno(), mode)
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        if path.resolve() != path or snapshot(path.name, parent_fd) != previous:
            raise ToolError("Conflito: o arquivo mudou durante a gravação.")
        os.replace(temporary, path.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
    finally:
        try:
            os.unlink(temporary, dir_fd=parent_fd)
        except FileNotFoundError:
            pass
        finally:
            os.close(parent_fd)


def write_plan(name: str, path: Path, previous: Snapshot, updated: str, state) -> Prepared:
    data = updated.encode("utf-8")
    if len(data) > MAX_FILE or "\0" in updated:
        raise ToolError("O resultado deve ser texto UTF-8 de até 8 MiB.")
    label = str(path.relative_to(state.root)) if path.is_relative_to(state.root) else str(path)
    diff = make_diff(previous.text, updated, label, previous.signature is not None)

    def run() -> dict:
        lock_dir = private_dir(state.permissions.store.directory / "locks")
        key = hashlib.sha256(os.fsencode(path)).hexdigest()
        fd = os.open(lock_dir / key, os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(fd, "r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if path.resolve() != path:
                raise ToolError("Conflito: o caminho mudou depois da aprovação.")
            if snapshot(path) != previous:
                raise ToolError("Conflito: o arquivo mudou depois da preparação. Releia antes de editar.")
            if previous.signature is None or updated != previous.text:
                path.parent.mkdir(parents=True, exist_ok=True)
                permissions = stat.S_IMODE(previous.signature[2]) if previous.signature else 0o644
                replace_checked(path, previous, data, permissions & 0o777)
                if state.touched:
                    state.touched(label)
        return {"path": label, "changed": previous.signature is None or updated != previous.text,
                "diff": diff}

    return Prepared(Action(name, str(path), (path,), mutates=True, diff=diff), run)


class ReadFile(Tool):
    name = "read_file"
    description = "Lê texto UTF-8 numerado. offset começa em 1 e limit padrão é 200."
    schema = obj(path=PATH, offset=integer(True, minimum=1), limit=integer(True, minimum=1, maximum=5000))
    read_only = True

    def prepare(self, args, state) -> Prepared:
        path = state.permissions.resolve(args["path"])
        offset, limit = args["offset"] or 1, args["limit"] or 200

        def run() -> dict:
            lines: list[str] = []
            used, next_offset, partial = 0, None, False
            crlf = False
            source, _ = open_text(path)
            with source:
                # Iterate in bounded chunks so a huge single line cannot exhaust memory.
                number = 0
                while raw := source.readline(30_001):
                    number += 1
                    complete = raw.endswith(b"\n") or len(raw) < 30_001
                    if number >= offset + limit:
                        next_offset = number
                        break
                    if number >= offset:
                        if b"\0" in raw:
                            raise ToolError("Arquivo binário. A leitura requer texto UTF-8.")
                        crlf = crlf or raw.endswith(b"\r\n")
                        line = f'{number:>6} | ' + raw.rstrip(b"\r\n").decode("utf-8", errors="replace")
                        if used + len(line) + 1 > 25_000:
                            if not lines:
                                lines.append(clip(line, 24_990))
                                next_offset = number + 1
                            else:
                                next_offset = number
                            partial = True
                            break
                        lines.append(line)
                        used += len(line) + 1
                    while not complete:
                        remainder = source.readline(30_001)
                        complete = remainder.endswith(b"\n") or len(remainder) < 30_001
            return {"path": args["path"], "offset": offset, "lines": "\n".join(lines),
                    "next_offset": next_offset, "observed_crlf": crlf, "truncated": partial}

        return Prepared(Action(self.name, str(path), (path,)), run)


class WriteFile(Tool):
    name = "write_file"
    description = "Cria ou sobrescreve um arquivo de texto UTF-8 com diff."
    schema = obj(path=PATH, content=CONTENT)

    def prepare(self, args, state) -> Prepared:
        path = state.permissions.resolve(args["path"])
        return write_plan(self.name, path, snapshot(path), args["content"], state)


class EditFile(Tool):
    name = "edit_file"
    description = "Substitui texto exato. Sem replace_all, exige exatamente uma ocorrência."
    schema = obj(path=PATH, **EDIT["properties"])

    def prepare(self, args, state) -> Prepared:
        path = state.permissions.resolve(args["path"])
        previous = snapshot(path)
        if previous.signature is None:
            raise ToolError("Arquivo inexistente. Use write_file para criar.")
        return write_plan(self.name, path, previous, apply_edit(previous.text, args), state)


class MultiEdit(Tool):
    name = "multi_edit"
    description = "Aplica edições exatas sequenciais e grava todas de uma vez se todas forem válidas."
    schema = obj(path=PATH, edits=array(EDIT, minItems=1, maxItems=100))

    def prepare(self, args, state) -> Prepared:
        path = state.permissions.resolve(args["path"])
        previous = snapshot(path)
        if previous.signature is None:
            raise ToolError("Arquivo inexistente. Use write_file para criar.")
        updated = previous.text
        for index, edit in enumerate(args["edits"], 1):
            try:
                updated = apply_edit(updated, edit)
            except ToolError as error:
                raise ToolError(f"Edição {index}: {error}") from error
            if len(updated) > MAX_FILE:
                raise ToolError("A sequência excede o tamanho máximo de um arquivo.")
        return write_plan(self.name, path, previous, updated, state)
