from __future__ import annotations

import fnmatch
import os
import shutil
from pathlib import Path

from pathspec import GitIgnoreSpec

from ..permissions import Action
from ..process import MARKER, run_process
from .base import Prepared, Tool, ToolError, boolean, integer, obj, string
from .files import PATH, open_text

PATTERN = string(minLength=1, maxLength=8192)
OPTIONAL_PATH = string(True, maxLength=4096)


def ignore_rules(directory: Path):
    path = directory / ".gitignore"
    try:
        source, _ = open_text(path)
    except (OSError, ToolError):
        return None
    with source:
        data = source.read(65_537)
    if len(data) > 65_536:
        return None
    return directory, GitIgnoreSpec.from_lines(data.decode("utf-8", errors="replace").splitlines())


def entries(directory: Path, base: Path, project: Path, permissions, depth: int):
    ancestors = []
    if directory.is_relative_to(project):
        ancestors = [parent for parent in reversed(directory.parents)
                     if parent.is_relative_to(project)]
    initial = [rule for parent in ancestors if (rule := ignore_rules(parent))]

    def walk(current: Path, remaining: int, inherited: list):
        local = ignore_rules(current)
        rules = [*inherited, local] if local else inherited
        with os.scandir(current) as scan:
            children = sorted(scan, key=lambda item: item.name.casefold())
        for child in children:
            if child.name == ".git":
                continue
            path = Path(child.path)
            if not permissions.can_discover(path, base):
                continue
            directory_child = child.is_dir(follow_symlinks=False)
            ignored = False
            for anchored, spec in rules:
                rel = path.relative_to(anchored).as_posix() + ("/" if directory_child else "")
                result = spec.check_file(rel)
                if result.include is not None:
                    ignored = result.include
            if ignored:
                continue
            yield path, directory_child
            if directory_child and remaining > 1:
                yield from walk(path, remaining - 1, rules)

    yield from walk(directory, depth, initial)


def matches_glob(relative: str, pattern: str) -> bool:
    parts = relative.split("/")
    wildcards = pattern.removeprefix("./").split("/")
    if len(wildcards) == 1:
        return fnmatch.fnmatchcase(parts[-1], wildcards[0])

    def matches(part: int, wildcard: int) -> bool:
        while wildcard < len(wildcards):
            expression = wildcards[wildcard]
            if expression == "**":
                return any(matches(index, wildcard + 1) for index in range(part, len(parts) + 1))
            if part >= len(parts) or not fnmatch.fnmatchcase(parts[part], expression):
                return False
            part += 1
            wildcard += 1
        return part == len(parts)

    return matches(0, 0)


def listing(path: Path, depth: int, state, pattern: str | None = None) -> dict:
    found = []
    scanned, used, truncated = 0, 0, False
    for item, directory in entries(path, path, state.root, state.permissions, depth):
        scanned += 1
        if scanned > 40_000:
            truncated = True
            break
        relative = item.relative_to(path).as_posix()
        if pattern and not matches_glob(relative, pattern):
            continue
        label = relative + ("/" if directory else " @" if item.is_symlink() else "")
        used += len(label) + 1
        if used > 25_000:
            truncated = True
            break
        found.append(label)
    if truncated:
        found.append(MARKER)
    return {"path": str(path), "entries": "\n".join(found), "truncated": truncated}


class Ls(Tool):
    name = "ls"
    description = "Lista pastas e arquivos imediatamente abaixo do caminho. null usa a raiz."
    schema = obj(path=OPTIONAL_PATH)
    read_only = True

    def prepare(self, args, state) -> Prepared:
        path = state.permissions.resolve(args["path"] or ".")
        return Prepared(Action(self.name, str(path), (path,)), lambda: listing(path, 1, state))


class Tree(Tool):
    name = "tree"
    description = "Lista uma árvore por caminhos relativos e respeita .gitignore. Profundidade padrão 3."
    schema = obj(path=OPTIONAL_PATH, depth=integer(True, minimum=1, maximum=30))
    read_only = True

    def prepare(self, args, state) -> Prepared:
        path = state.permissions.resolve(args["path"] or ".")
        depth = args["depth"] or 3
        return Prepared(Action(self.name, str(path), (path,)), lambda: listing(path, depth, state))


class Glob(Tool):
    name = "glob"
    description = "Busca nomes por glob (*, ?, [], **). Respeita .gitignore e omite .git."
    schema = obj(pattern=PATTERN, path=OPTIONAL_PATH)
    read_only = True

    def prepare(self, args, state) -> Prepared:
        path = state.permissions.resolve(args["path"] or ".")
        pattern = args["pattern"]
        if len(pattern.split("/")) > 30 or pattern.split("/").count("**") > 5:
            raise ToolError("O padrão glob é complexo demais; delimite o caminho de busca.")
        return Prepared(Action(self.name, str(path), (path,)),
                        lambda: listing(path, 64, state, pattern))


class Grep(Tool):
    name = "grep"
    description = "Busca uma regex com ripgrep. Campos -i, -A e -B controlam caixa e linhas de contexto."
    schema = obj(pattern=PATTERN, path=OPTIONAL_PATH, glob=string(True, maxLength=4096),
                 **{"-i": boolean(True), "-A": integer(True, minimum=0, maximum=30),
                    "-B": integer(True, minimum=0, maximum=30)})
    read_only = True

    def prepare(self, args, state) -> Prepared:
        path = state.permissions.resolve(args["path"] or ".")

        def run() -> dict:
            if not shutil.which("rg"):
                raise ToolError("ripgrep ausente. No Termux, execute pkg install ripgrep.")
            argv = ["rg", "--no-config", "--hidden", "--no-follow", "--color=never", "--line-number",
                    "--with-filename", "--max-columns=500", "--max-count=100",
                    "--glob=!.git", "--glob=!**/.git/**"]
            if args["glob"]:
                argv += ["--glob", args["glob"]]
            if args["-i"]:
                argv.append("--ignore-case")
            argv += ["-A", str(args["-A"] or 0), "-B", str(args["-B"] or 0)]
            cwd, target = (path, ".") if path.is_dir() else (path.parent, path.name)
            result = run_process([*argv, "-e", args["pattern"], "--", target], cwd, 30)
            data = result.as_dict()
            data["ok"] = result.exit_code in (0, 1) and not result.timed_out
            data["matches"] = result.exit_code == 0
            return data

        return Prepared(Action(self.name, str(path), (path,)), run)
