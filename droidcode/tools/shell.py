from __future__ import annotations

from ..permissions import Action
from ..process import run_process
from .base import Prepared, Tool, integer, obj, string


class Bash(Tool):
    name = "bash"
    description = ("Executa Bash em subprocesso sem entrada interativa. Retorna stdout, stderr, "
                   "exit code e timeout. cwd null usa a raiz.")
    schema = obj(command=string(minLength=1, maxLength=60_000),
                 timeout=integer(True, minimum=1, maximum=3600), cwd=string(True, maxLength=4096))

    def prepare(self, args, state) -> Prepared:
        cwd = state.permissions.resolve(args["cwd"] or ".")
        command = args["command"]
        timeout = args["timeout"] or state.permissions.config.bash_timeout

        def run() -> dict:
            result = run_process(["bash", "--noprofile", "--norc", "-c", command], cwd, timeout)
            data = {"ok": result.exit_code == 0 and not result.timed_out and not result.password_prompt,
                    **result.as_dict(), "command": command}
            if result.password_prompt:
                data["error"] = "Foi detectado um pedido de senha. Rode o comando manualmente."
            elif result.timed_out:
                data["error"] = f"Comando interrompido após {timeout}s."
            return data

        return Prepared(Action(self.name, command, (cwd,), mutates=True, command=command, cwd=cwd), run)
