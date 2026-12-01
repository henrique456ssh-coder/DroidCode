from __future__ import annotations

import json
import os
import subprocess
import shutil
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

import httpx

from droidcode.agent import Agent
from droidcode.cli import parse_args, slash
from droidcode.config import Config, ConfigStore
from droidcode.context import tokens
from droidcode.permissions import Permissions
from droidcode.process import MARKER, run_process
from droidcode.providers import OpenAICompatible, Provider, Reply, Usage
from droidcode.session import SessionStore
from droidcode.tools import Registry
from droidcode.tools.base import ToolState
from droidcode.tools.web import WebFetch


def function(name, arguments, call_id="call_01"):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)}}


def reply(*calls, text=None):
    message = {"role": "assistant", "content": text}
    if calls:
        message["tool_calls"] = list(calls)
    return Reply(message, Usage(25, 10))


class TestUI:
    def __init__(self, approval="n"):
        self.approval = approval
        self.approvals = []
        self.notices = []
        self.todos = []
        self.chunks = []

    def approve(self, *args):
        self.approvals.append(args)
        return self.approval, None

    def status(self, _label):
        return nullcontext()

    def stream(self):
        return nullcontext(self.chunks.append)

    def notice(self, text):
        self.notices.append(text)

    def intermediate(self, _text):
        pass

    def tool_start(self, _name, _raw):
        pass

    def tool_end(self, _index, _result, _seconds):
        pass


class Scripted(Provider):
    model = "fake"

    def __init__(self, *steps):
        self.steps = iter(steps)
        self.requests = []

    def stream_chat(self, messages, tools, on_text):
        self.requests.append((messages, tools))
        step = next(self.steps)
        if callable(step):
            step = step(messages, tools, on_text)
        if step.message.get("content"):
            on_text(step.message["content"])
        return step


class ProjectTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.root = self.base / "project"
        self.root.mkdir()
        self.store = ConfigStore(self.base / "state")
        self.config = Config(mode="auto", model="fake", context_tokens=32000)
        self.ui = TestUI()
        self.registry = Registry(ToolState(Permissions(self.root, self.config, self.store, self.ui.approve)))

    def tool(self, name, **arguments):
        return json.loads(self.registry.execute(name, json.dumps(arguments)))

    def agent(self, provider):
        sessions = SessionStore(self.store.directory)
        session = sessions.create(self.root, provider.model)
        self.addCleanup(session.close)
        return Agent(self.config, self.store, provider, session, self.ui), sessions

    def test_numbered_read_diff_and_exact_conflict(self):
        path = self.root / "lines.txt"
        original = "".join(f"linha {i:03d}\n" for i in range(1, 301))
        path.write_text(original)
        data = self.tool("read_file", path="lines.txt", offset=150, limit=3)
        self.assertEqual(data["next_offset"], 153)
        self.assertEqual(data["lines"].splitlines()[0], "   150 | linha 150")
        output = self.tool("edit_file", path="lines.txt", old_string="linha 150",
                           new_string="linha editada", replace_all=False)
        self.assertTrue(output["ok"], output)
        self.assertIn("@@ -147,7 +147,7 @@", output["diff"])
        self.assertIn("-linha 150\n+linha editada", output["diff"])
        before = path.read_text()
        self.assertEqual(len(before.splitlines()), 300)
        conflict = self.tool("edit_file", path="lines.txt", old_string="linha",
                             new_string="x", replace_all=False)
        self.assertFalse(conflict["ok"])
        self.assertIn("300 ocorrências", conflict["error"])
        self.assertEqual(path.read_text(), before)

    def test_atomic_edit_preserves_file_on_second_conflict(self):
        path = self.root / "atomic.txt"
        path.write_bytes(b"first\r\nsecond\r\n")
        result = self.tool("multi_edit", path="atomic.txt", edits=[
            {"old_string": "first\r\n", "new_string": "new\r\n", "replace_all": False},
            {"old_string": "missing", "new_string": "x", "replace_all": False},
        ])
        self.assertFalse(result["ok"])
        self.assertEqual(path.read_bytes(), b"first\r\nsecond\r\n")
        self.assertEqual(self.tool("write_file", path="sub/empty.txt", content="")["ok"], True)
        self.assertTrue((self.root / "sub" / "empty.txt").is_file())

    def test_concurrent_update_and_preview(self):
        path = self.root / "edit.txt"
        path.write_text("first\n")
        self.config.mode = "ask"

        def approve(action, _explanation, _remember):
            self.assertIn("-first\n+next", action.diff)
            path.write_text("external\n")
            return "s", None

        self.registry.state.permissions.prompt = approve
        data = self.tool("edit_file", path="edit.txt", old_string="first", new_string="next",
                         replace_all=False)
        self.assertFalse(data["ok"])
        self.assertIn("mudou", data["error"])
        self.assertEqual(path.read_text(), "external\n")

    def test_external_link_requires_read_before_preview(self):
        outside = self.base / "secret.txt"
        outside.write_text("private-data\n")
        (self.root / "link.txt").symlink_to(outside)
        denied = self.tool("edit_file", path="link.txt", old_string="private-data",
                           new_string="changed", replace_all=False)
        self.assertEqual(denied["kind"], "denied")
        self.assertEqual(len(self.ui.approvals), 1)
        self.assertEqual(self.ui.approvals[0][0].name, "read_file")
        self.assertFalse(self.ui.approvals[0][0].diff)
        self.assertEqual(outside.read_text(), "private-data\n")

    def test_denied_tool_keeps_agent_alive(self):
        self.config.mode = "ask"
        provider = Scripted(reply(function("write_file", {"path": "denied.txt", "content": "data"})),
                            reply(text="A edição foi negada."), reply(text="A sessão continua."))
        agent, _ = self.agent(provider)
        outcome = agent.turn("Escreva um arquivo")
        self.assertIn("negada", outcome.text)
        self.assertFalse((self.root / "denied.txt").exists())
        payload = provider.requests[1][0]
        self.assertEqual(json.loads(payload[-1]["content"])["kind"], "denied")
        self.assertEqual(agent.turn("Continua?").text, "A sessão continua.")

    def test_allowlist_and_reapproval_after_command_edit(self):
        self.config.mode = "ask"
        self.config.allow = ("printf *",)
        self.assertTrue(self.tool("bash", command="printf yes", cwd=None, timeout=1)["ok"])
        self.assertFalse(self.tool("bash", command="printf yes > ../out", cwd=None, timeout=1)["ok"])
        self.assertFalse((self.base / "out").exists())
        asked = []

        def approve(action, _explanation, _remember):
            asked.append(action.command)
            return ("e", "rm -rf .") if len(asked) == 1 else ("n", None)

        self.registry.state.permissions.prompt = approve
        result = self.tool("bash", command="sleep 1", cwd=None, timeout=1)
        self.assertEqual(result["kind"], "denied")
        self.assertEqual(asked, ["sleep 1", "rm -rf ."])

    def test_always_is_literal_and_persisted(self):
        self.config.mode = "ask"
        self.ui.approval = "a"
        result = self.tool("write_file", path="data[abc].txt", content="first")
        self.assertTrue(result["ok"], result)
        self.ui.approval = "n"
        fresh = Permissions(self.root, self.store.load(environment=False), self.store, self.ui.approve)
        fresh.config.mode = "ask"
        self.registry = Registry(ToolState(fresh))
        self.assertTrue(self.tool("write_file", path="data[abc].txt", content="second")["ok"])
        self.assertFalse(self.tool("write_file", path="dataa.txt", content="x")["ok"])

    def test_resume_repairs_interrupted_batch_and_truncated_record(self):
        sessions = SessionStore(self.store.directory)
        session = sessions.create(self.root, "fake")
        path = session.path
        session.message({"role": "user", "content": "navegue"})
        session.message(reply(function("read_file", {})).message)
        session.record("todos", items=[{"text": "ver erro", "status": "pending"}])
        id_ = session.id
        session.close()
        with path.open("ab") as raw:
            raw.write(b'{"event":')
        resumed = sessions.open(id_, self.root)
        self.addCleanup(resumed.close)
        self.assertEqual(resumed.data.messages[-1]["role"], "tool")
        self.assertEqual(json.loads(resumed.data.messages[-1]["content"])["kind"], "interrupted")
        self.assertEqual(resumed.data.todos[0]["text"], "ver erro")
        self.assertEqual(sessions.list(self.root)[0].title, "navegue")
        with self.assertRaisesRegex(ValueError, "aberta"):
            sessions.open(id_, self.root)

    def test_cancel_stream_and_continue(self):
        def interrupted(_messages, _tools, emit):
            emit("parcial")
            raise KeyboardInterrupt

        agent, sessions = self.agent(Scripted(interrupted, reply(text="retomado")))
        with self.assertRaises(KeyboardInterrupt):
            agent.turn("mensagem 1")
        self.assertEqual(self.ui.chunks, ["parcial"])
        self.assertEqual(agent.turn("mensagem 2").text, "retomado")
        id_ = agent.session.id
        agent.session.close()
        reopened = sessions.open(id_, self.root)
        self.addCleanup(reopened.close)
        self.assertIn("interrompido", reopened.data.messages[1]["content"])
        self.assertFalse(any("parcial" == msg["content"] for msg in reopened.data.messages))

    def test_simulated_200k_context_preserves_repo_rules_decisions_and_todos(self):
        self.config.context_tokens = 200_000
        (self.root / "AGENT.md").write_text("MARCADOR-PERMANENTE\n")

        def summarize(messages, tools, _emit):
            self.assertEqual(tools, [])
            self.assertIn("Use SQLite", messages[1]["content"])
            self.assertNotIn("RAWSECRET" * 40, messages[1]["content"])
            return reply(text="Decisão preservada: usar SQLite.")

        def finish(messages, tools, _emit):
            self.assertTrue(tools)
            self.assertIn("MARCADOR-PERMANENTE", messages[0]["content"])
            self.assertIn("Decisão preservada: usar SQLite", messages[0]["content"])
            self.assertIn("db.py", messages[0]["content"])
            self.assertIn("Revisar migração", messages[0]["content"])
            self.assertNotIn("RAWSECRET", str(messages))
            self.assertLess(tokens(messages) + tokens(tools), 150_000)
            return reply(text="Compactado.")

        agent, _ = self.agent(Scripted(summarize, finish))
        agent.session.message({"role": "user", "content": "Use SQLite"})
        agent.session.message(reply(function("read_file", {"path": "db.py"})).message)
        agent.session.message({"role": "tool", "tool_call_id": "call_01",
                               "content": json.dumps({"ok": True, "lines": "RAWSECRET" * 70_000})})
        agent.session.message({"role": "assistant", "content": "Decidi usar SQLite."})
        self.assertGreater(tokens(agent.session.data.messages), 200_000)
        agent.session.record("touched", path="db.py")
        agent.session.record("todos", items=[{"text": "Revisar migração", "status": "pending"}])
        self.assertEqual(agent.turn("Confira o plano.").text, "Compactado.")

    def test_subagent_isolated_and_read_only(self):
        def sub(messages, tools, _emit):
            self.assertNotIn("pai privado", str(messages))
            self.assertIn("ache o teste", str(messages))
            names = {item["function"]["name"] for item in tools}
            self.assertTrue({"grep", "read_file"} <= names)
            self.assertTrue(names.isdisjoint({"task", "bash", "edit_file", "todo_write"}))
            return reply(text="Achei tests/test_core.py.")

        def final(messages, _tools, _emit):
            self.assertEqual(json.loads(messages[-1]["content"])["summary"], "Achei tests/test_core.py.")
            return reply(text="Localizei o teste.")

        agent, _ = self.agent(Scripted(reply(function("task", {
            "subagent": "exploração", "prompt": "ache o teste",
        })), sub, final))
        self.assertEqual(agent.turn("pai privado").text, "Localizei o teste.")

    def test_plan_and_schema_reject_malformed_calls(self):
        self.config.mode = "plan"
        registry = Registry(self.registry.state, read_only=True)
        self.assertEqual(json.loads(registry.execute("bash", "{}"))["kind"], "unavailable")
        invalid = json.loads(registry.execute("read_file", '{"path":".","offset":true,"limit":null}'))
        self.assertIn("offset", invalid["error"])
        extra = json.loads(registry.execute("read_file", '{"path":".","offset":null,"limit":null,"x":1}'))
        self.assertIn("extras", extra["error"])
        duplicate = json.loads(registry.execute("read_file", '{"path":".","path":"x","offset":null,"limit":null}'))
        self.assertIn("duplicado", duplicate["error"])

    def test_timeout_password_and_bounded_output(self):
        with patch.dict(os.environ, {"DROIDCODE_API_KEY": "test-secret"}):
            result = run_process(["bash", "-c", 'printf "%s" "$DROIDCODE_API_KEY"; printf error >&2; sleep 6'],
                                 self.root, 1)
        self.assertTrue(result.timed_out)
        self.assertLess(result.seconds, 3)
        self.assertNotIn("secret", result.stdout)
        self.assertEqual(result.stderr, "error")
        password = run_process(["bash", "-c", "printf 'Password: ' >&2; sleep 6"], self.root, 4)
        self.assertTrue(password.password_prompt)
        self.assertLess(password.seconds, 2)
        large = run_process(["bash", "-c", "printf FIRST; yes data | head -n 4000; printf LAST"], self.root, 3)
        self.assertTrue(large.stdout.startswith("FIRST"))
        self.assertTrue(large.stdout.endswith("LAST"))
        self.assertIn(MARKER, large.stdout)

    @unittest.skipUnless(shutil.which("rg") and shutil.which("git"), "git e rg necessários")
    def test_discovery_and_git_commit_approval(self):
        def git(*args):
            return subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True, text=True)

        git("init", "-q")
        git("config", "user.name", "DroidCode Test")
        git("config", "user.email", "test@example.invalid")
        (self.root / ".gitignore").write_text("ignored.txt\n")
        (self.root / "ignored.txt").write_text("needle\n")
        (self.root / "found.py").write_text("before\nneedle\nafter\n")
        self.assertEqual(self.tool("glob", pattern="**/*.py", path=None)["entries"], "found.py")
        grep = self.tool("grep", pattern="NEEDLE", path=None, glob=None,
                         **{"-i": True, "-A": 1, "-B": 1})
        self.assertTrue(grep["ok"], grep)
        self.assertIn("after", grep["stdout"])
        self.assertNotIn("ignored.txt", grep["stdout"])
        git("add", "found.py")
        self.assertEqual(self.tool("git_commit", message="pending")["kind"], "denied")
        self.assertIn("+needle", self.ui.approvals[-1][0].diff)
        self.ui.approval = "s"
        commit = self.tool("git_commit", message="approved")
        self.assertTrue(commit["ok"], commit)
        self.assertIn("approved", self.tool("git_log", limit=1)["stdout"])
        self.assertIn(".gitignore", self.tool("git_status")["stdout"])

    def test_slash_resume_and_clear(self):
        provider = Scripted(reply(text="primeira"))
        agent, sessions = self.agent(provider)
        agent.turn("salve")
        first = agent.session.id
        self.assertTrue(slash("/clear", agent, sessions))
        new = agent.session
        self.assertNotEqual(new.id, first)
        self.assertTrue(slash(f"/resume {first}", agent, sessions))
        self.assertEqual(agent.session.data.messages[0]["content"], "salve")
        self.addCleanup(agent.session.close)


class EndpointTest(unittest.TestCase):
    def test_provider_retry_sse_usage_and_vendor_metadata(self):
        requests = []

        def respond(request):
            requests.append(request)
            if len(requests) == 1:
                return httpx.Response(429, headers={"Retry-After": "0"})
            def event(delta, finish=None):
                return {"choices": [{"delta": delta, "finish_reason": finish}]}
            packets = [
                event({"content": "Olá"}),
                event({"tool_calls": [{"index": 0, "id": "call_a",
                                       "function": {"name": "read_file", "arguments": '{"path"'}}]}),
                event({"tool_calls": [{"index": 0, "function": {"arguments": ':"a"}'},
                                       "extra_content": {"google": {"thought_signature": "sig"}}}]}),
                event({}, "tool_calls"),
                {"usage": {"prompt_tokens": 5, "completion_tokens": 7, "cost": 0.003}},
            ]
            body = "".join(f"data: {json.dumps(packet)}\n\n" for packet in packets) + "data: [DONE]\n\n"
            return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

        output = []
        client = httpx.Client(transport=httpx.MockTransport(respond))
        with patch.dict(os.environ, {"DROIDCODE_API_KEY": "test-key"}):
            provider = OpenAICompatible(Config(), client)
        self.addCleanup(provider.close)
        result = provider.stream_chat([{"role": "user", "content": "test"}], [], output.append)
        self.assertEqual(requests[-1].url.path, "/api/v1/chat/completions")
        self.assertEqual(requests[-1].headers["Authorization"], "Bearer test-key")
        self.assertEqual(output, ["Olá"])
        self.assertEqual(result.usage, Usage(5, 7, 0.003))
        call = result.message["tool_calls"][0]
        self.assertEqual(json.loads(call["function"]["arguments"]), {"path": "a"})
        self.assertEqual(call["extra_content"]["google"]["thought_signature"], "sig")

    def test_web_public_dns_pinning_redirect_and_markdown(self):
        client_type = httpx.Client
        def respond(request):
            self.assertEqual(request.url.host, "93.184.216.34")
            self.assertEqual(request.headers["Host"], "example.test")
            self.assertEqual(request.extensions["sni_hostname"], "example.test")
            if request.url.path == "/start":
                return httpx.Response(302, headers={"location": "/doc"})
            return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"},
                                  text='<h1>Title</h1><script>ignored</script><p><a href="/x">X</a></p>')

        with patch("droidcode.tools.web.socket.getaddrinfo",
                   return_value=[(2, 1, 6, "", ("93.184.216.34", 0))]), patch(
            "droidcode.tools.web.httpx.Client",
            side_effect=lambda **opts: client_type(transport=httpx.MockTransport(respond), **opts),
        ):
            result = WebFetch.fetch(httpx.URL("https://example.test/start"))
        self.assertIn("# Title", result["markdown"])
        self.assertIn("[X](<https://example.test/x>)", result["markdown"])
        self.assertNotIn("ignored", result["markdown"])

    def test_print_normalization(self):
        args = parse_args(["--root", ".", "--mode", "plan", "--print", "Olá"])
        self.assertEqual((args.root, args.mode, args.command, args.prompt), (".", "plan", "chat", "Olá"))
        args = parse_args(["run", "--mode", "auto", "Olá"])
        self.assertEqual((args.command, args.mode, args.prompt), ("run", "auto", "Olá"))


if __name__ == "__main__":
    unittest.main()
