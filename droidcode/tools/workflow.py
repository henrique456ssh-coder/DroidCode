from ..permissions import Action
from .base import Prepared, Tool, ToolError, array, obj, string

TODO_SCHEMA = array(obj(text=string(minLength=1, maxLength=300),
                        status=string(enum=["pending", "in_progress", "done"])), maxItems=40)


class TodoWrite(Tool):
    name = "todo_write"
    description = "Substitui a lista de tarefas da sessão. status: pending, in_progress ou done."
    schema = obj(items=TODO_SCHEMA)

    def prepare(self, args, state) -> Prepared:
        if state.todos is None:
            raise ToolError("Lista de tarefas indisponível neste contexto.")
        items = args["items"]

        def run():
            state.todos(items)
            return {"count": len(items), "items": items}

        return Prepared(Action(self.name, f"{len(items)} itens"), run)


class Task(Tool):
    name = "task"
    description = ("Delega exploração focada a um subagente isolado, apenas leitura. "
                   "Retorna somente o resumo.")
    schema = obj(subagent=string(minLength=1, maxLength=80),
                 prompt=string(minLength=1, maxLength=16_000))
    read_only = True

    def prepare(self, args, state) -> Prepared:
        if state.task is None:
            raise ToolError("Subagentes aninhados estão indisponíveis.")
        return Prepared(Action(self.name, args["subagent"]),
                        lambda: {"summary": state.task(args["subagent"], args["prompt"])})
