from __future__ import annotations

import fnmatch
import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .config import Config, ConfigStore, is_shared


class PermissionDenied(RuntimeError):
    pass


@dataclass(frozen=True)
class Action:
    name: str
    target: str = ""
    paths: tuple[Path, ...] = ()
    mutates: bool = False
    command: str | None = None
    cwd: Path | None = None
    diff: str = ""
    explicit: bool = False


@dataclass(frozen=True)
class ShellAssessment:
    contained: bool
    protected: bool
    can_remember: bool


class Permissions:
    def __init__(self, root: Path, config: Config, store: ConfigStore, prompt: Callable):
        self.root = root
        self.config = config
        self.store = store
        self.prompt = prompt

    def resolve(self, value: str) -> Path:
        supplied = Path(value).expanduser()
        path = (self.root / supplied).resolve()
        if is_shared(path) and not self.config.shared_storage:
            raise PermissionDenied("Armazenamento compartilhado exige --shared.")
        return path

    def can_discover(self, path: Path, base: Path) -> bool:
        try:
            resolved = path.resolve()
        except (OSError, RuntimeError):
            return False
        return resolved.is_relative_to(base) and (
            self.config.shared_storage or not is_shared(resolved)
        )

    def _shell(self, action: Action) -> ShellAssessment:
        command = action.command or ""
        protected = bool(re.search(
            r"(?i)(?<![\w.-])(?:sudo|doas|su|run-as|rm|shred|unlink|mkfs(?:\.[\w]+)?)\b"
            r"|\bgit\b[^\r\n;&|]*\b(?:push|commit|reset|clean|rebase)\b", command,
        ))
        conservative = bool(re.fullmatch(r"[\w./@+=,: -]+", command)) and "\n" not in command
        if not conservative:
            return ShellAssessment(False, protected, False)
        words = shlex.split(command)
        if not words:
            return ShellAssessment(False, protected, False)
        for word in words[1:]:
            value = word.split("=", 1)[-1]
            # A colon can be a remote, a scp-style target, or a URI.
            if value.startswith(("/", "~")) or ":" in value:
                return ShellAssessment(False, protected, False)
            if "/" in value or not value.startswith("-"):
                try:
                    possible = self.resolve(str((action.cwd or self.root) / value))
                except (PermissionDenied, OSError, RuntimeError):
                    return ShellAssessment(False, protected, False)
                if not possible.is_relative_to(self.root):
                    return ShellAssessment(False, protected, False)
        program, *arguments = words
        # These commands have contained effects with the accepted argument shapes.
        contained = (
            (program in {"pwd", "true", "false"} and not arguments)
            or (program in {"ls", "cat", "head", "tail", "wc", "stat", "mkdir", "touch"}
                and all(not arg.startswith("-") for arg in arguments) and bool(arguments))
            or (program == "mkdir" and len(arguments) > 1 and arguments[0] == "-p"
                and all(not arg.startswith("-") for arg in arguments[1:]))
            or (program == "echo")
            or (program == "printf" and bool(arguments) and not arguments[0].startswith("-"))
        )
        return ShellAssessment(contained, protected, True)

    def authorize(self, action: Action) -> tuple[bool, str | None]:
        outside = any(not path.is_relative_to(self.root) for path in action.paths)
        mode = self.config.mode
        if mode == "plan":
            if action.mutates or action.command:
                raise PermissionDenied("Modo plan permite apenas ferramentas de leitura.")
            if outside:
                raise PermissionDenied("Modo plan restringe a leitura à raiz do projeto.")
            return True, None

        shell = self._shell(action) if action.command is not None else None
        if shell is None:
            mandatory = outside or action.explicit
            remembered = f"tool:{action.name}:{action.target}" if action.mutates else None
            if not mandatory:
                if not action.mutates or mode == "auto" or self._allowed(remembered):
                    return True, None
            explanation = "Caminho fora da raiz" if outside else ""
        else:
            mandatory = outside or shell.protected
            remembered = f"bash:{action.cwd}:{action.command}" if shell.can_remember else None
            if not mandatory and shell.can_remember:
                if (self._allowed(remembered) or self._allowed(action.command)
                        or (mode == "auto" and shell.contained)):
                    return True, None
            explanation = "Diretório fora da raiz" if outside else ""
            if not shell.contained:
                explanation = "O comando pode acessar caminhos fora da raiz."
            if shell.protected:
                explanation = "Comando destrutivo, publicação ou elevação de privilégio."

        if mandatory:
            remembered = None
        choice, replacement = self.prompt(action, explanation, remembered is not None)
        if choice == "e" and shell is not None and replacement and replacement.strip():
            return False, replacement.strip()
        if choice == "s":
            return True, None
        if choice == "a" and remembered:
            pattern = self.store.allow(remembered, literal=True)
            self.config.allow = (*self.config.allow, pattern)
            return True, None
        raise PermissionDenied("Permissão negada. A sessão continua disponível.")

    def _allowed(self, value: str | None) -> bool:
        return value is not None and any(fnmatch.fnmatchcase(value, rule)
                                         for rule in self.config.allow)
