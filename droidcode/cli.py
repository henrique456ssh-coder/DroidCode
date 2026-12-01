from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import sys
import time
from pathlib import Path

from . import __version__
from .agent import Agent
from .config import MODES, ConfigStore
from .providers import OpenAICompatible
from .session import SessionStore
from .tui import Terminal

HELP = """\
/compact — compacta o histórico agora
/clear — começa uma sessão e arquiva a atual
/cost — mostra tokens e custo, quando disponível
/model [nome] — mostra ou troca o modelo
/mode [ask|plan|auto] — mostra ou troca o modo
/resume [número|id] — lista ou retoma sessões da raiz
/tool [número] — consulta chamadas do último turno
/exit — encerra
Alt+M alterna o modo. Dois Ctrl+C em até 1,5s encerram."""

COMMANDS = {"chat", "run", "config", "doctor"}


def parse_args(argv: list[str]) -> argparse.Namespace:
    common = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS)
    common.add_argument("--root", metavar="PATH", help="raiz do projeto")
    common.add_argument("--mode", choices=MODES, help="modo de permissão")
    common.add_argument("--shared", action="store_true", help="autoriza armazenamento compartilhado")
    common.add_argument("--print", dest="print_mode", action="store_true", help="só resultado no stdout")
    parser = argparse.ArgumentParser(prog="droidcode", description="Agente de código para Termux",
                                     parents=[common])
    parser.add_argument("--version", action="version", version=__version__)
    subs = parser.add_subparsers(dest="command")
    for name, description in (("chat", "abre a sessão interativa"), ("run", "executa um turno em pipe")):
        sub = subs.add_parser(name, help=description, parents=[common])
        sub.add_argument("prompt", nargs="?", help="instrução em linguagem natural")
        sub.add_argument("--resume", metavar="ID", help="retoma a sessão informada")

    configure = subs.add_parser("config", help="mostra ou grava configuração", parents=[common])
    commands = configure.add_subparsers(dest="config_command")
    commands.add_parser("show", help="mostra a configuração efetiva")
    setter = commands.add_parser("set", help="grava uma opção TOML")
    setter.add_argument("key")
    setter.add_argument("value")
    allow = commands.add_parser("allow", help="grava um padrão glob de comandos confiáveis")
    allow.add_argument("pattern")
    subs.add_parser("doctor", help="verifica o ambiente local", parents=[common])

    # Allow plain "droidcode --print PROMPT" as well as the explicit chat subcommand.
    if "--print" in argv:
        index = 0
        while index < len(argv) and argv[index].startswith("--"):
            index += 2 if argv[index] in ("--root", "--mode") else 1
        if index < len(argv) and argv[index] not in COMMANDS:
            argv = [*argv[:index], "chat", *argv[index:]]
    return parser.parse_args(argv)


def doctor(config) -> int:
    missing = []
    print(f"Python {platform.python_version()} · {platform.machine()}")
    for name in ("bash", "git", "rg"):
        result = shutil.which(name)
        print(f"{name}  {result or 'ausente'}")
        if not result:
            missing.append(name)
    print(f"PREFIX  {os.environ.get('PREFIX', '(não definido)')}")
    print(f"Raiz    {config.project_root()}")
    print(f"Modelo  {config.model}")
    print(f"API key {'configurada' if config.api_key else 'ausente (opcional para servidor local)'}")
    return 1 if missing else 0


def slash(text: str, agent: Agent, sessions: SessionStore) -> bool:
    ui = agent.ui
    command, _, arg = text.partition(" ")
    arg = arg.strip()
    if command == "/exit":
        return False
    if command == "/help":
        ui.notice(HELP)
    elif command == "/compact":
        changed = agent.compact()
        ui.notice("Contexto compactado." if changed else "A sessão ainda não tem histórico para compactar.")
    elif command == "/clear":
        replacement = sessions.create(agent.session.root, agent.provider.model)
        agent.session.close()
        agent.session = replacement
        agent.last_tools.clear()
        ui.todos = []
        ui.notice(f"Nova sessão {replacement.id}. A anterior está em /resume.")
    elif command == "/cost":
        usage = agent.session.data.usage
        if not usage:
            ui.notice("A sessão ainda não registrou chamadas.")
        for model, data in usage.items():
            line = f"{model} · {data['input']} entrada · {data['output']} saída"
            if data["estimated"]:
                line += f" · {data['estimated']} contagens estimadas"
            price = f"US$ {data['usd']:.6f}" if data["priced"] else "custo indisponível"
            if 0 < data["priced"] < data["requests"]:
                price += f" ({data['priced']}/{data['requests']} chamadas)"
            ui.notice(f"{line}\n{price}")
    elif command == "/model":
        if arg:
            agent.session.record("model", model=arg)
            agent.provider.model = arg
        ui.notice(agent.provider.model)
    elif command == "/mode":
        if arg in MODES:
            agent.config.mode = arg
        elif arg:
            ui.notice("Use /mode ask, /mode plan ou /mode auto.")
            return True
        ui.notice(f"Modo {agent.config.mode}")
    elif command == "/resume":
        entries = sessions.list(agent.session.root)
        if not arg:
            for number, item in enumerate(entries[:20], 1):
                active = " · atual" if item.id == agent.session.id else ""
                ui.notice(f"{number}. {item.title}{active}\n   {item.created[:16].replace('T', ' ')} · {item.id}")
            if not entries:
                ui.notice("Nenhuma sessão nesta raiz.")
        else:
            id_ = arg
            if arg.isdecimal() and len(arg) < 8:
                number = int(arg)
                if not 1 <= number <= min(20, len(entries)):
                    raise ValueError("Número fora da lista de sessões.")
                id_ = entries[number - 1].id
            if id_ != agent.session.id:
                replacement = sessions.open(id_, agent.session.root)
                agent.session.close()
                agent.session = replacement
                agent.provider.model = replacement.data.model or agent.config.model
                ui.todos = replacement.data.todos
                agent.last_tools.clear()
            ui.notice(f"Sessão {agent.session.id} · {agent.provider.model}")
    elif command == "/tool":
        if not agent.last_tools:
            ui.notice("Nenhuma chamada no último turno.")
        elif not arg:
            for index, (name, _) in enumerate(agent.last_tools, 1):
                ui.notice(f"{index}. {name}")
        elif arg.isdecimal() and 1 <= int(arg) <= len(agent.last_tools):
            name, value = agent.last_tools[int(arg) - 1]
            ui.notice(name)
            data = json.loads(value)
            for key, item in data.items():
                ui.notice(f"{key}\n{item}" if isinstance(item, str) else f"{key} = {item}")
        else:
            ui.notice("Informe o número que aparece após /tool.")
    else:
        ui.notice("Comando desconhecido. Consulte /help.")
    return True


def loop(agent: Agent, sessions: SessionStore, initial_prompt: str | None = None) -> int:
    ui = agent.ui
    ui.start(agent.session.root, agent.provider.model)
    last_cancel = 0.0
    while True:
        try:
            if initial_prompt is not None:
                text, initial_prompt = initial_prompt, None
            else:
                text = ui.prompt()
            if not text:
                continue
            if text.startswith("/"):
                if not slash(text, agent, sessions):
                    return 0
            else:
                result = agent.turn(text)
                ui.final(result.text, error=bool(result.status))
            last_cancel = 0.0
        except EOFError:
            return 0
        except KeyboardInterrupt:
            current = time.monotonic()
            if last_cancel and current - last_cancel <= 1.5:
                return 130
            last_cancel = current
            ui.notice("Cancelado. Ctrl+C de novo para sair.")
        except (OSError, ValueError) as error:
            ui.notice(str(error))


def main(argv: list[str] | None = None) -> int:
    args = parse_args(list(sys.argv[1:] if argv is None else argv))
    store = ConfigStore()
    provider = None
    agent = None
    session = None
    try:
        config = store.load()
        if args.command == "config":
            action = args.config_command or "show"
            if action == "set":
                store.set(args.key, args.value)
                print(f"{args.key} salvo.")
            elif action == "allow":
                store.allow(args.pattern)
                print("Padrão salvo.")
            else:
                sys.stdout.write(store.format(config))
            return 0
        if hasattr(args, "root"):
            config.root = args.root
        if hasattr(args, "mode"):
            config.mode = args.mode
        if getattr(args, "shared", False):
            config.shared_storage = True
        if args.command == "doctor":
            return doctor(config)

        root = config.project_root()
        batch = args.command == "run" or getattr(args, "print_mode", False) or not sys.stdin.isatty()
        prompt = getattr(args, "prompt", None)
        if batch and not prompt and not sys.stdin.isatty():
            prompt = sys.stdin.read().strip()
        if batch and not prompt:
            raise ValueError("Informe um prompt como argumento ou pela entrada padrão.")
        sessions = SessionStore(store.directory)
        resume = getattr(args, "resume", None)
        session = sessions.open(resume, root) if resume else sessions.create(root, config.model)
        provider = OpenAICompatible(config)
        if resume and session.data.model:
            provider.model = session.data.model
        ui = Terminal(interactive=not batch, config=config)
        ui.todos = session.data.todos
        agent = Agent(config, store, provider, session, ui)
        if batch:
            result = agent.turn(prompt)
            ui.final(result.text, error=bool(result.status))
            return result.status
        return loop(agent, sessions, prompt)
    except (OSError, ValueError) as error:
        print(f"DroidCode: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Cancelado.", file=sys.stderr)
        return 130
    finally:
        if provider is not None:
            provider.close()
        if agent is not None:
            agent.session.close()
        elif session is not None:
            session.close()
