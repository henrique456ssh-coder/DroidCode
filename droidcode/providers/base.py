from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

Message = dict[str, Any]


class ProviderError(RuntimeError):
    pass


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    usd: float | None = None


@dataclass
class Reply:
    message: Message
    usage: Usage = field(default_factory=Usage)
    finish_reason: str = ""


class Provider(ABC):
    model: str

    @abstractmethod
    def stream_chat(
        self, messages: list[Message], tools: list[dict], on_text: Callable[[str], None]
    ) -> Reply:
        """Stream visible text and return the assembled assistant message."""

    def close(self) -> None:
        """Release resources owned by the provider, if any."""
