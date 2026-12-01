from __future__ import annotations

import fcntl
import json
import os
import stat
import tempfile
import tomllib
from dataclasses import dataclass, fields, replace
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

MODES = ("ask", "plan", "auto")
KEY_ENV = "DROIDCODE_API_KEY"


def private_dir(path: Path) -> Path:
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    return path


def atomic_write(path: Path, data: bytes, mode: int = 0o600) -> None:
    descriptor, temporary = tempfile.mkstemp(prefix=".droidcode-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as output:
            os.fchmod(output.fileno(), mode)
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


@dataclass
class Config:
    base_url: str = "https://openrouter.ai/api/v1"
    model: str = "openai/gpt-5-mini"
    root: str = ""
    mode: str = "ask"
    context_tokens: int = 32000
    bash_timeout: int = 120
    request_timeout: int = 90
    max_iterations: int = 40
    shared_storage: bool = False
    wire_strict: bool = False
    stream_usage: bool = True
    input_usd_per_million: float = 0.0
    output_usd_per_million: float = 0.0
    allow: tuple[str, ...] = ()

    @property
    def api_key(self) -> str:
        return os.environ.get(KEY_ENV, "").strip()

    def validate(self) -> None:
        url = urlsplit(self.base_url)
        if (url.scheme not in ("http", "https") or not url.hostname
                or url.username or url.password or url.query or url.fragment):
            raise ValueError("base_url deve ser uma URL HTTP(S) sem credenciais, query ou fragmento.")
        if url.port is not None and not 1 <= url.port <= 65535:
            raise ValueError("A porta do endpoint precisa estar entre 1 e 65535.")
        if not self.model.strip() or self.mode not in MODES:
            raise ValueError("Informe um modelo e um modo válido.")
        bounds = {"context_tokens": (1024, 2_000_000), "bash_timeout": (1, 3600),
                  "request_timeout": (1, 600), "max_iterations": (1, 200)}
        for key, (minimum, maximum) in bounds.items():
            if not minimum <= getattr(self, key) <= maximum:
                raise ValueError(f"{key} deve ficar entre {minimum} e {maximum}.")
        for price in (self.input_usd_per_million, self.output_usd_per_million):
            if not 0 <= price < float("inf"):
                raise ValueError("Os preços devem ser finitos e não negativos.")

    def project_root(self) -> Path:
        if self.root:
            root = Path(self.root).expanduser().resolve(strict=True)
        else:
            cwd = Path.cwd().resolve()
            root = next((directory for directory in (cwd, *cwd.parents)
                         if (directory / ".git").exists()), cwd)
        if not root.is_dir():
            raise ValueError(f"Raiz inválida: {root}")
        if is_shared(root) and not self.shared_storage:
            raise ValueError("Raiz no armazenamento compartilhado. Use --shared para autorizar.")
        return root


@lru_cache(maxsize=8)
def shared_roots(home: Path) -> tuple[Path, ...]:
    home_storage = home / "storage"
    candidates = (
        home_storage,
        home_storage / "shared",
        Path("/storage"),
        Path("/sdcard"),
        Path("/mnt/sdcard"),
        Path("/mnt/media_rw"),
    )
    return tuple(dict.fromkeys((*candidates, *(item.resolve() for item in candidates))))


def is_shared(path: Path) -> bool:
    return any(path.is_relative_to(candidate) for candidate in shared_roots(Path.home()))


@dataclass(frozen=True)
class RepositoryInstructions:
    text: str = ""

    @classmethod
    def read(cls, root: Path, max_bytes: int, allow_shared: bool = False) -> RepositoryInstructions:
        path = root / "AGENT.md"
        if not path.exists() and not path.is_symlink():
            return cls()
        target = path.resolve(strict=True)
        if not target.is_relative_to(root) or (is_shared(target) and not allow_shared):
            raise ValueError("AGENT.md deve apontar para um arquivo dentro da raiz autorizada.")
        if not stat.S_ISREG(target.stat().st_mode):
            raise ValueError("AGENT.md precisa ser um arquivo regular.")
        with target.open("rb") as source:
            data = source.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError("AGENT.md excede o orçamento de contexto. Aumente context_tokens.")
        return cls(data.decode("utf-8"))


class ConfigStore:
    def __init__(self, directory: Path | None = None):
        self.directory = directory if directory is not None else Path.home() / ".droidcode"
        self.path = self.directory / "config.toml"

    def load(self, *, environment: bool = True) -> Config:
        config = Config()
        if self.path.exists():
            with self.path.open("rb") as stream:
                data = tomllib.load(stream)
            for item in fields(Config):
                if item.name not in data:
                    continue
                value = data[item.name]
                default = getattr(config, item.name)
                if item.name == "allow":
                    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
                        raise ValueError("allow deve ser uma lista de padrões de texto.")
                    value = tuple(value)
                elif type(value) is not type(default):
                    if isinstance(default, float) and type(value) is int:
                        value = float(value)
                    else:
                        raise ValueError(f"Tipo inválido em {item.name}.")
                setattr(config, item.name, value)
        if environment:
            for name in ("base_url", "model", "root"):
                value = os.environ.get(f"DROIDCODE_{name.upper()}")
                if value:
                    setattr(config, name, value)
        config.validate()
        return config

    def _update(self, change) -> Config:
        private_dir(self.directory)
        descriptor = os.open(self.directory / "config.lock", os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(descriptor, "r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            config = change(self.load(environment=False))
            config.validate()
            atomic_write(self.path, self.format(config).encode("utf-8"))
            return config

    def set(self, name: str, value: str) -> Config:
        def change(config: Config) -> Config:
            if name not in {item.name for item in fields(Config)} or name == "allow":
                raise ValueError("Opção desconhecida. Para a allowlist, use config allow.")
            previous = getattr(config, name)
            if isinstance(previous, bool):
                if value.lower() not in ("true", "false"):
                    raise ValueError("Use true ou false.")
                converted = value.lower() == "true"
            else:
                converted = type(previous)(value)
            return replace(config, **{name: converted})
        return self._update(change)

    def allow(self, pattern: str, *, literal: bool = False) -> str:
        if not pattern.strip() or "\n" in pattern:
            raise ValueError("Padrão vazio ou multilinha.")
        if literal:
            pattern = "".join({"*": "[*]", "?": "[?]", "[": "[[]"}.get(char, char)
                              for char in pattern)
        self._update(lambda config: replace(config, allow=tuple(dict.fromkeys((*config.allow, pattern)))))
        return pattern

    @staticmethod
    def format(config: Config) -> str:
        lines = []
        for item in fields(config):
            value = getattr(config, item.name)
            if isinstance(value, str):
                encoded = json.dumps(value, ensure_ascii=False)
            elif isinstance(value, tuple):
                encoded = json.dumps(value, ensure_ascii=False)
            else:
                encoded = str(value).lower()
            lines.append(f"{item.name} = {encoded}")
        return "\n".join(lines) + "\n"
