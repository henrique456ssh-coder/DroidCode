from __future__ import annotations

import os
from pathlib import Path

from ..permissions import Action
from ..process import run_process
from .base import Prepared, Tool, ToolError, boolean, integer, obj, string

GIT = ["git", "--no-pager", "-c", "core.fsmonitor=false", "-c", "color.ui=false"]


def git_run(root: Path, argv: list[str], timeout: int = 30) -> dict:
    location = run_process([*GIT, "rev-parse", "--show-toplevel", "--absolute-git-dir"], root, 8)
    if location.exit_code != 0:
        raise ToolError("A raiz selecionada não está em um repositório Git.")
    lines = location.stdout.rstrip("\n").splitlines()
    if len(lines) != 2 or Path(lines[0]).resolve() != root:
        raise ToolError("A raiz do DroidCode deve coincidir com a raiz do Git.")
    git_dir = Path(lines[1]).resolve()
    if not git_dir.is_relative_to(root):
        raise ToolError("Os metadados do Git estão fora da raiz. Use bash com aprovação.")
    common = run_process([*GIT, "rev-parse", "--git-common-dir"], root, 8)
    if common.exit_code != 0 or not (root / common.stdout.rstrip("\n")).resolve().is_relative_to(root):
        raise ToolError("O diretório comum do Git está fora da raiz. Use bash com aprovação.")
    result = run_process([*GIT, *argv], root, timeout)
    return {"ok": result.exit_code == 0 and not result.timed_out, **result.as_dict()}


class GitStatus(Tool):
    name = "git_status"
    description = "Mostra o estado do repositório."
    schema = obj()
    read_only = True

    def prepare(self, args, state) -> Prepared:
        return Prepared(Action(self.name, str(state.root), (state.root,)),
                        lambda: git_run(state.root, ["--no-optional-locks", "status", "--short", "--branch"]))


class GitDiff(Tool):
    name = "git_diff"
    description = "Mostra diff do repositório. staged true mostra a área de preparação. path null mostra tudo."
    schema = obj(staged=boolean(True), path=string(True, maxLength=4096))
    read_only = True

    def prepare(self, args, state) -> Prepared:
        path = state.permissions.resolve(args["path"] or ".")
        if not path.is_relative_to(state.root):
            raise ToolError("git_diff exige um caminho do repositório.")
        options = ["--cached"] if args["staged"] else []
        arguments = ["--literal-pathspecs", "diff", "--no-ext-diff", "--no-textconv",
                     *options, "--", os.fspath(path.relative_to(state.root))]
        return Prepared(Action(self.name, str(path), (path,)),
                        lambda: git_run(state.root, arguments))


class GitLog(Tool):
    name = "git_log"
    description = "Mostra commits recentes. Limite padrão 15."
    schema = obj(limit=integer(True, minimum=1, maximum=100))
    read_only = True

    def prepare(self, args, state) -> Prepared:
        limit = args["limit"] or 15
        return Prepared(Action(self.name, str(state.root), (state.root,)),
                        lambda: git_run(state.root, ["log", "--oneline", "-n", str(limit)]))


class GitCommit(Tool):
    name = "git_commit"
    description = "Cria um commit apenas com o que já está no índice. Sempre requer aprovação."
    schema = obj(message=string(minLength=1, maxLength=4000))

    def prepare(self, args, state) -> Prepared:
        message = args["message"]
        opts = ["diff", "--cached", "--no-ext-diff", "--no-textconv"]
        preview = git_run(state.root, opts)
        if not preview["ok"]:
            raise ToolError(preview["stderr"] or "Não foi possível obter o diff preparado.")

        def run() -> dict:
            current = git_run(state.root, opts)
            if not current["ok"] or current["stdout"] != preview["stdout"]:
                raise ToolError("A área de preparação mudou depois da aprovação. Confira o diff.")
            return git_run(state.root, ["commit", "-m", message],
                           state.permissions.config.bash_timeout)

        target = f"{state.root}\n{message}"
        return Prepared(Action(self.name, target, (state.root,), mutates=True,
                               diff=preview["stdout"], explicit=True), run)
