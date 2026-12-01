from __future__ import annotations

from contextlib import nullcontext

import httpx

from ..permissions import Action, PermissionDenied
from ..providers import ProviderError
from ..process import clip
from .base import ToolError, ToolState, encode_result, parse_arguments, validate
from .discovery import Glob, Grep, Ls, Tree
from .files import EditFile, MultiEdit, ReadFile, WriteFile
from .git import GitCommit, GitDiff, GitLog, GitStatus
from .shell import Bash
from .web import WebFetch
from .workflow import Task, TodoWrite

TOOL_TYPES = (
    ReadFile, WriteFile, EditFile, MultiEdit, Bash, Glob, Grep, Ls, Tree,
    GitStatus, GitDiff, GitLog, GitCommit, TodoWrite, WebFetch, Task,
)
FILE_WRITES = {"write_file", "edit_file", "multi_edit"}


class Registry:
    def __init__(self, state: ToolState, *, read_only: bool = False, isolated: bool = False):
        self.state = state
        self.read_only = read_only
        self.tools = {tool.name: tool for kind in TOOL_TYPES if (tool := kind())
                      and (not read_only or tool.read_only)
                      and (not isolated or tool.name != "task")}

    def definitions(self) -> list[dict]:
        strict = self.state.permissions.config.wire_strict
        return [tool.definition(strict) for tool in self.tools.values()]

    def execute(self, name: str, raw: str) -> str:
        return encode_result(self._execute(name, raw))

    def _execute(self, name: str, raw: str) -> dict:
        tool = self.tools.get(name)
        if tool is None:
            return {"ok": False, "error": "Ferramenta indisponível neste modo.", "kind": "unavailable"}
        try:
            arguments = parse_arguments(raw, tool.schema)
            permissions = self.state.permissions
            if name in FILE_WRITES:
                path = permissions.resolve(arguments["path"])
                if not path.is_relative_to(permissions.root):
                    inspection = Action("read_file", str(path), (path,))
                    self.state.observe(inspection)
                    permissions.authorize(inspection)
            for _ in range(10):
                prepared = tool.prepare(arguments, self.state)
                self.state.observe(prepared.action)
                allowed, replacement = permissions.authorize(prepared.action)
                if allowed:
                    for path in prepared.action.paths:
                        if permissions.resolve(str(path)) != path:
                            raise ToolError("O caminho mudou depois da preparação.")
                    with self.state.busy(name) if self.state.busy else nullcontext():
                        return {"ok": True, **prepared.run()}
                arguments["command"] = replacement
                validate(arguments, tool.schema)
            raise PermissionDenied("Limite de revisões da aprovação alcançado.")
        except PermissionDenied as error:
            return {"ok": False, "kind": "denied", "error": str(error)}
        except httpx.HTTPError as error:
            status = getattr(getattr(error, "response", None), "status_code", None)
            detail = f"HTTP {status}" if status else type(error).__name__
            return {"ok": False, "kind": "tool_error", "error": f"Falha ao buscar a página ({detail})."}
        except (ToolError, ProviderError, OSError, UnicodeError, ValueError, RuntimeError,
                RecursionError) as error:
            return {"ok": False, "kind": "tool_error", "error": clip(str(error), 4000)}
        except Exception as error:
            return {"ok": False, "kind": "tool_error",
                    "error": f"Falha inesperada da ferramenta ({type(error).__name__})."}
