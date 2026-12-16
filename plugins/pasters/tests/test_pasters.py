"""python3 tests/test_pasters.py  (no network, no clipboard)"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "../skills/export/scripts/pasters.py")
spec = importlib.util.spec_from_file_location("pasters", SCRIPT)
pasters = importlib.util.module_from_spec(spec)
sys.dont_write_bytecode = True
spec.loader.exec_module(pasters)


def rec(uuid, parent, kind, content, **extra):
    message = {"content": content}
    message.update(extra.pop("message", {}))
    return dict({"uuid": uuid, "parentUuid": parent, "type": kind, "message": message,
                 "timestamp": "2026-12-16T00:00:00Z"}, **extra)


def text(t):
    return [{"type": "text", "text": t}]


class Render(unittest.TestCase):
    def test_rewound_branch_is_left_out(self):
        md = pasters.render([rec("1", None, "user", "first"), rec("2", "1", "assistant", text("abandoned")),
                             rec("3", "1", "assistant", text("kept"))])
        self.assertIn("kept", md)
        self.assertNotIn("abandoned", md)

    def test_compaction_keeps_the_original_messages(self):
        md = pasters.render([
            rec("1", None, "user", "before"), rec("2", "1", "assistant", text("answer")),
            {"uuid": "3", "parentUuid": None, "logicalParentUuid": "2", "type": "system"},
            rec("4", "3", "user", "SUMMARY", isCompactSummary=True), rec("5", "4", "user", "after")])
        self.assertIn("before", md)
        self.assertIn("after", md)
        self.assertNotIn("SUMMARY", md)

    def test_export_request_is_trimmed(self):
        md = pasters.render([
            rec("1", None, "user", "question"), rec("2", "1", "assistant", text("answer")),
            rec("3", "2", "user", "<command-message>pasters:export</command-message>\n"
                "<command-name>/pasters:export</command-name>\n<command-args>1d</command-args>"),
            rec("4", "3", "user", "SKILL BODY", isMeta=True), rec("5", "4", "assistant", text("Exporting"))])
        self.assertIn("answer", md)
        for gone in ("pasters:export", "SKILL BODY", "Exporting"):
            self.assertNotIn(gone, md)

    def test_every_command_name_is_trimmed(self):
        for command in pasters.COMMANDS:
            md = pasters.render([
                rec("1", None, "user", "question"), rec("2", "1", "assistant", text("answer")),
                rec("3", "2", "user", "<command-name>%s</command-name>" % command),
                rec("4", "3", "user", "[Request interrupted by user]"),
                rec("5", "4", "user", "<command-name>%s</command-name>" % command)])
            self.assertTrue(md.endswith("answer\n"), command)

    def test_failed_attempt_and_retry_are_trimmed(self):
        command = "<command-name>/pasters:export</command-name>"
        md = pasters.render([
            rec("1", None, "user", "question"), rec("2", "1", "assistant", text("answer")),
            rec("3", "2", "user", command), rec("4", "3", "assistant", text("it failed")),
            rec("5", "4", "user", command)])
        self.assertTrue(md.endswith("answer\n"))

    def test_injected_text_and_sidechains_are_left_out(self):
        md = pasters.render([
            rec("1", None, "user", "hi<system-reminder>hidden</system-reminder>"),
            rec("2", "1", "assistant", text("sub"), isSidechain=True),
            rec("3", "1", "user", "noise", origin={"kind": "task-notification"}),
            rec("4", "3", "assistant", text("hello"))])
        self.assertIn("## User\n\nhi\n", md)
        for gone in ("hidden", "sub", "noise"):
            self.assertNotIn(gone, md)

    def test_parallel_tool_calls_survive(self):
        def call(i):
            return [{"type": "tool_use", "name": "Tool" + i, "input": {}}]

        def result(i):
            return [{"type": "tool_result", "content": "out" + i}]
        m = {"message": {"id": "m1"}}
        md = pasters.render([
            rec("1", None, "user", "go"), rec("2", "1", "assistant", call("A"), **m),
            rec("3", "2", "assistant", call("B"), message={"id": "m1"}), rec("4", "2", "user", result("A")),
            rec("5", "3", "user", result("B")), rec("6", "5", "assistant", text("done"))], tools=True)
        for kept in ("ToolA", "ToolB", "outA", "outB"):
            self.assertIn(kept, md)

    def test_title_priority(self):
        records = [rec("1", None, "user", "prompt"), {"customTitle": "mine"}, {"aiTitle": "auto"}]
        self.assertTrue(pasters.render(records).startswith("# mine\n"))
        self.assertTrue(pasters.render(records, title="given").startswith("# given\n"))
        self.assertTrue(pasters.render(records[:1]).startswith("# prompt\n"))


class Redact(unittest.TestCase):
    def check(self, line, secret):
        clean, counts = pasters.redact(line)
        self.assertNotIn(secret, clean)
        self.assertTrue(counts)

    def test_secrets(self):
        hexa = "0123456789abcdef" * 2
        for line, secret in [
                ('"Authorization": "Bearer %s"' % hexa, hexa), ("sk-ant-api03-" + hexa, hexa),
                ("ghp_" + hexa, hexa), ("MY_API_KEY=" + hexa, hexa), ('"db_password": "hunter22"', "hunter22"),
                ("postgres://ryan:p4ss@host/db", "p4ss"), ("https://pasters.io/d/abc" + hexa, hexa),
                ("https://example.com/file?sig=" + hexa, hexa),
                ("-----BEGIN RSA PRIVATE KEY-----\n%s\n-----END RSA PRIVATE KEY-----" % hexa, hexa)]:
            with self.subTest(line[:20]):
                self.check(line, secret)

    def test_unterminated_key_does_not_swallow_the_rest(self):
        clean, _ = pasters.redact("-----BEGIN PRIVATE KEY-----\n" + "MIIabc123+/" * 5 + "\n\nThe rest stays.")
        self.assertNotIn("MIIabc", clean)
        self.assertIn("The rest stays.", clean)

    def test_environment_values(self):
        os.environ["SOME_TOKEN"] = "correct horse battery"
        self.addCleanup(os.environ.pop, "SOME_TOKEN")
        self.check("it was correct horse battery", "battery")

    def test_ordinary_text_is_untouched(self):
        for line in ("the token: something", "max_tokens: 4096", "commit " + "a1" * 20, "TOKEN=$MY_SECRET_TOKEN1",
                     "Basic understanding of things", "https://pasters.io/abcde.md"):
            with self.subTest(line):
                self.assertEqual(pasters.redact(line), (line, {}))


class Browser(unittest.TestCase):
    URL = "https://pasters.io/abcde.md"

    def test_custom_command_gets_the_url(self):
        with tempfile.TemporaryDirectory() as d:
            script = os.path.join(d, "opener")
            with open(script, "w") as f:
                f.write('#!/bin/sh\nprintf %%s "$1" > %s/seen\n' % d)
            os.chmod(script, 0o755)
            with mock.patch.dict(os.environ, {"PASTERS_OPEN_CMD": script}):
                self.assertEqual(pasters.open_url(self.URL), "opened")
            with open(d + "/seen") as f:
                self.assertEqual(f.read(), self.URL)

    def test_only_iterm_clients_get_the_escape_code(self):
        with tempfile.TemporaryDirectory() as d:
            for name in ("iterm", "other"):
                open(os.path.join(d, name), "w").close()
            clients = "%s/iterm iTerm2 3.6.1\n%s/other xterm\n" % (d, d)
            replies = [mock.Mock(stdout="$3\n"), mock.Mock(stdout=clients)]
            with mock.patch.dict(os.environ, {"TMUX": "x"}), mock.patch.object(pasters.shutil, "which"), \
                    mock.patch.object(pasters.subprocess, "run", side_effect=replies):
                self.assertTrue(pasters.open_in_iterm(self.URL))
            with open(d + "/iterm") as f:
                self.assertEqual(f.read(), "\033]1337;OpenURL=:aHR0cHM6Ly9wYXN0ZXJzLmlvL2FiY2RlLm1k\a")
            self.assertEqual(os.path.getsize(d + "/other"), 0)

    def test_helper_respects_open_false(self):
        with mock.patch.object(pasters, "copy", return_value="pbcopy"), \
                mock.patch.object(pasters, "open_url", return_value="opened") as opener:
            self.assertIn("not requested", pasters.call_tool("copy_paste_url", {"url": self.URL, "open": False}))
            opener.assert_not_called()
            self.assertIn("browser: opened", pasters.call_tool("copy_paste_url", {"url": self.URL}))

    def test_no_browser_is_reported(self):
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(pasters.shutil, "which", return_value=None):
            self.assertIsNone(pasters.open_url(self.URL))


class Safety(unittest.TestCase):
    def test_both_skills_say_the_same(self):
        skills = os.path.join(os.path.dirname(SCRIPT), "../..")
        with open(skills + "/export/SKILL.md") as a, open(skills + "/export-pasters/SKILL.md") as b:
            self.assertEqual(a.read().replace("\nname: export\n", "\nname: export-pasters\n", 1), b.read())

    def test_never_guesses_a_session(self):
        for bad in (None, "", "*", "../../etc/passwd"):
            with self.assertRaises(pasters.Failure):
                pasters.find_transcript(bad)

    def test_mcp(self):
        calls = [{"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                 {"method": "notifications/initialized"}, {"id": 2, "method": "tools/list"},
                 {"id": 3, "method": "prompts/list"}, {"id": 4, "method": "prompts/get", "params": {"name": "export"}},
                 {"id": 5, "method": "tools/call",
                  "params": {"name": "copy_paste_url", "arguments": {"url": "https://evil.example/x"}}},
                 {"id": 6, "method": "nope"}]
        out = subprocess.run([sys.executable, SCRIPT, "--mcp"], capture_output=True, text=True, timeout=20,
                             input="".join(json.dumps(dict(c, jsonrpc="2.0")) + "\n" for c in calls)).stdout
        replies = {r["id"]: r for r in map(json.loads, out.splitlines())}
        self.assertEqual(sorted(replies), [1, 2, 3, 4, 5, 6])
        self.assertEqual({t["name"] for t in replies[2]["result"]["tools"]},
                         {"export_session", "paste_markdown", "copy_paste_url"})
        self.assertEqual(replies[3]["result"]["prompts"][0]["name"], "export")
        self.assertTrue(replies[4]["result"]["messages"][0]["content"]["text"])
        self.assertTrue(replies[5]["result"]["isError"])
        self.assertEqual(replies[6]["error"]["code"], -32601)


if __name__ == "__main__":
    unittest.main()
