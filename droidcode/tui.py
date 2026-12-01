from __future__ import annotations

import json
import os
import re
import sys
import time
from contextlib import contextmanager

from prompt_toolkit import PromptSession
from prompt_toolkit.completion import WordCompleter
from prompt_toolkit.key_binding import KeyBindings
from rich.console import Console, Group
from rich.live import Live
from rich.markdown import Markdown
from rich.spinner import Spinner
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text

from .config import MODES
from .process import clip

COMMANDS = ["/help", "/compact", "/clear", "/cost", "/model", "/mode", "/resume", "/tool", "/exit"]
MASCOT = "\n".join((
    "     ▄",
    "  ▄▄███▄▄",
    " ▐█ ▪ ▪ █▌",
    "  ▀▄███▄▀",
    "    ▝ ▘",
))
CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


def clean(text: str) -> str:
    return CONTROLS.sub("", text)


class Terminal:
    def __init__(self, *, interactive: bool, config):
        self.interactive = interactive
        self.config = config
        self.no_color = "NO_COLOR" in os.environ
        self.console = Console(stderr=True, no_color=self.no_color,
                               color_system=None if self.no_color else "auto", highlight=False)
        self.todos: list[dict] = []
        self.input = None
        self.approval_pending = False
        if interactive:
            bindings = KeyBindings()

            @bindings.add("escape", "m")
            def cycle(event):
                if self.approval_pending:
                    return
                self.config.mode = MODES[(MODES.index(self.config.mode) + 1) % len(MODES)]
                event.app.invalidate()

            self.input = PromptSession(key_bindings=bindings, completer=WordCompleter(COMMANDS),
                                       complete_while_typing=False, enable_open_in_editor=False,
                                       color_depth="DEPTH_1_BIT" if self.no_color else None)

    def start(self, root, model: str) -> None:
        if not self.interactive:
            return
        banner = Table.grid(padding=(0, 2))
        banner.add_column(no_wrap=True)
        banner.add_column(vertical="middle", overflow="fold")
        details = Text.assemble(("DroidCode", "bold bright_cyan"), "\n",
                                f"{self.config.mode} · {clean(model)}")
        banner.add_row(Text(MASCOT, style="bright_cyan"), details)
        self.console.print(banner)
        self.notice(str(root))

    def _todos(self) -> str:
        if not self.todos:
            return ""
        summary = " · ".join(f"{symbol} {clean(item['text'])}" for item in self.todos
                             if (symbol := {"pending": "○", "in_progress": "◐", "done": "✓"}
                                 .get(item["status"])))
        return clip(summary, max(20, self.console.width * 2 - 12))

    def _toolbar(self) -> str:
        controls = "Ctrl+C cancela" if self.approval_pending else "Alt+M  /help"
        footer = f"{self.config.mode}  {controls}"
        todos = self._todos()
        return f"{footer}\n{todos}" if todos else footer

    def prompt(self, label: str = "droid › ") -> str:
        if self.input is None:
            raise EOFError()
        return self.input.prompt(label, bottom_toolbar=self._toolbar).strip()

    def notice(self, text: str) -> None:
        self.console.print(Text(clean(text)), soft_wrap=False)

    def approve(self, action, explanation: str, remember: bool) -> tuple[str, str | None]:
        if not self.interactive:
            return "n", None
        self.console.print(Text(f"Permissão · {action.name}", style="bold yellow"))
        description = action.target if action.cwd is None else f"{action.cwd}\n{action.command}"
        self.notice(description)
        if explanation:
            self.notice(explanation)
        if action.diff:
            self.console.print(Syntax(clean(action.diff), "diff", word_wrap=True,
                                      background_color="default"))
        choices = ["s uma vez"]
        if remember:
            choices.append("a sempre")
        choices.append("n negar")
        if action.command is not None:
            choices.append("e editar")
        self.approval_pending = True
        try:
            choice = self.prompt(" / ".join(choices) + " › ").lower()
            if choice == "e" and action.command is not None:
                replacement = self.input.prompt("Comando › ", default=action.command,
                                                bottom_toolbar=self._toolbar)
                return "e", replacement
            return choice, None
        except EOFError:
            return "n", None
        finally:
            self.approval_pending = False

    @contextmanager
    def status(self, label: str):
        if not self.interactive or not self.console.is_terminal:
            yield
            return
        start = time.monotonic()
        spinner = Spinner("dots")

        def render():
            spinner.update(text=Text(f"{clean(label)} · {time.monotonic() - start:.1f}s"))
            return Group(spinner, Text(self._todos(), style="dim")) if self.todos else spinner

        with Live(console=self.console, get_renderable=render, refresh_per_second=8, transient=True):
            yield

    @contextmanager
    def stream(self):
        if not self.interactive or not self.console.is_terminal:
            yield lambda _: None
            return
        start = time.monotonic()
        pending: list[str] = []
        spinner = Spinner("dots")

        def render():
            spinner.update(text=Text(f"Respondendo · {time.monotonic() - start:.1f}s"))
            visible = clean("".join(pending)[-9000:])
            parts = [spinner]
            if visible:
                parts.append(Markdown(visible, hyperlinks=False))
            if self.todos:
                parts.append(Text(self._todos(), style="dim"))
            return Group(*parts)

        with Live(console=self.console, get_renderable=render, refresh_per_second=8, transient=True):
            yield pending.append

    def final(self, text: str, *, error: bool = False) -> None:
        if error:
            self.notice(text)
        elif self.interactive:
            self.console.print(Markdown(clean(text), hyperlinks=False))
        else:
            sys.stdout.write(clean(text) + "\n")
            sys.stdout.flush()

    def intermediate(self, text: str) -> None:
        if self.interactive:
            self.console.print(Markdown(clean(text), hyperlinks=False))

    def tool_start(self, name: str, raw: str) -> None:
        if not self.interactive:
            return
        try:
            args = json.loads(raw)
            values = (args.get(key) for key in ("command", "path", "pattern", "subagent", "url", "message"))
            detail = next((value for value in values if isinstance(value, str) and value), "")
        except (ValueError, AttributeError, RecursionError):
            detail = ""
        heading = f"▶ {name}: {' '.join(detail.split())}" if detail else f"▶ {name}"
        self.notice(clip(heading, max(48, self.console.width - 2)))

    def tool_end(self, index: int, result: dict, seconds: float) -> None:
        if self.interactive:
            ok = result.get("ok")
            self.console.print(Text(f"  {'✔' if ok else '✖'} {seconds:.1f}s  /tool {index}",
                                    style="green" if ok else "yellow"))
