from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from maa_planner.agy_cli import (
    AgyCLIError,
    AgyCLIRequest,
    DEFAULT_AGY_MODEL,
    agy_effort,
    agy_environment,
    agy_model,
    build_agy_argv,
    doctor,
    full_access_settings,
    run_agy_request,
    run_structured_agy_request,
    workspace_write_settings,
)


def _write_stub(directory: Path, body: str, name: str = "fake-agy") -> Path:
    path = directory / name
    path.write_text(f"#!{sys.executable}\n{textwrap.dedent(body)}", encoding="utf-8")
    path.chmod(stat.S_IRWXU)
    return path


class AgyCLITests(unittest.TestCase):
    def test_defaults_and_argv_modes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            cwd = Path(directory)
            schema = cwd / "schema.json"
            settings = cwd / "settings.json"
            self.assertEqual(DEFAULT_AGY_MODEL, "gemini-4-neon-xhigh")
            self.assertEqual(
                agy_model({}, variable="MAA_AGY_RECOVERY_MODEL"),
                "gemini-4-neon-xhigh",
            )
            self.assertIsNone(agy_effort({}, variable="MAA_AGY_RECOVERY_EFFORT"))

            full_req = AgyCLIRequest(
                prompt="repair",
                output_schema={"type": "object"},
                cwd=cwd,
                sandbox="full-access",
                model=DEFAULT_AGY_MODEL,
                timeout_seconds=120,
                environment={"HOME": directory},
                settings=full_access_settings(cwd),
                resume_conversation_id="conv-1234",
            )
            full_argv = build_agy_argv(
                full_req, binary="/usr/bin/agy", schema_path=schema, settings_path=settings
            )
            self.assertIn("--dangerously-skip-permissions", full_argv)
            self.assertNotIn("--sandbox", full_argv)
            self.assertIn("--disable-slash-commands", full_argv)
            self.assertEqual(full_argv[full_argv.index("--model") + 1], "gemini-4-neon-xhigh")
            self.assertEqual(full_argv[full_argv.index("--conversation") + 1], "conv-1234")
            self.assertEqual(full_argv[full_argv.index("--print-timeout") + 1], "120s")
            self.assertTrue(full_req.settings["allowNonWorkspaceAccess"])
            self.assertFalse(full_req.settings["enableTerminalSandbox"])
            self.assertEqual(full_req.settings["toolPermission"], "always-proceed")
            self.assertIn("mcp(*)", full_req.settings["permissions"]["deny"])

            sbx_req = AgyCLIRequest(
                prompt="maintain",
                output_schema={"type": "object"},
                cwd=cwd,
                sandbox="workspace-write",
                model=DEFAULT_AGY_MODEL,
                effort="xhigh",
                timeout_seconds=600,
                environment={"HOME": directory},
                settings=workspace_write_settings(cwd),
            )
            sbx_argv = build_agy_argv(
                sbx_req, binary="/usr/bin/agy", schema_path=schema, settings_path=settings
            )
            self.assertIn("--sandbox", sbx_argv)
            self.assertEqual(sbx_argv[sbx_argv.index("--mode") + 1], "accept-edits")
            self.assertEqual(sbx_argv[sbx_argv.index("--effort") + 1], "xhigh")
            self.assertNotIn("--dangerously-skip-permissions", sbx_argv)
            self.assertFalse(sbx_req.settings["allowNonWorkspaceAccess"])
            self.assertTrue(sbx_req.settings["enableTerminalSandbox"])
            self.assertEqual(sbx_req.settings["toolPermission"], "proceed-in-sandbox")
            self.assertEqual(
                set(sbx_req.settings["permissions"]["deny"]),
                {"mcp(*)", "read_url(*)", "execute_url(*)"},
            )

    def test_stream_json_persists_conversation_and_ignores_unknown_events(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            capture = root / "captured.json"
            stub = _write_stub(
                root,
                f"""
                import json, sys
                from pathlib import Path
                argv = sys.argv[1:]
                settings_path = argv[argv.index("--settings") + 1]
                schema_path = argv[argv.index("--json-schema") + 1]
                line = sys.stdin.readline()
                Path({str(capture)!r}).write_text(json.dumps({{
                    "argv": argv,
                    "stdin": json.loads(line),
                    "settings": json.loads(Path(settings_path).read_text()),
                    "schema": json.loads(Path(schema_path).read_text()),
                }}))
                print(json.dumps({{"event": "init", "conversation_id": "conv-abc-123", "init": {{"cwd": "."}}}}), flush=True)
                print(json.dumps({{"event": "future_progress", "extra_field": 42}}), flush=True)
                print(json.dumps({{"event": "result", "result": {{
                    "conversation_id": "conv-abc-123",
                    "status": "SUCCESS",
                    "response": "{{\\"ok\\": true}}",
                    "structured_output": {{"ok": True}},
                    "future_metric": 99,
                }}}}), flush=True)
                """,
            )
            state_path = root / "state/agy-conversation.json"
            context = {
                "failed_run_id": "20260828T000000.000000Z-12345678",
                "attempt_id": "b" * 32,
                "base_head": "c" * 40,
                "scope_sha256": "d" * 64,
            }
            large_prompt = "P" * (200 * 1024)
            req = AgyCLIRequest(
                prompt=large_prompt,
                output_schema={"type": "object", "properties": {"ok": {"type": "boolean"}}},
                cwd=root,
                sandbox="full-access",
                model=DEFAULT_AGY_MODEL,
                timeout_seconds=30,
                environment=agy_environment({"HOME": directory, "PATH": os.environ.get("PATH", "")}),
                settings=full_access_settings(root),
                conversation_id_path=state_path,
                conversation_state_context=context,
                agy_bin=str(stub),
            )
            parsed = run_structured_agy_request(req, max_output_bytes=4096)
            self.assertEqual(parsed, {"ok": True})
            captured = json.loads(capture.read_text(encoding="utf-8"))
            self.assertEqual(captured["stdin"]["event"], "user")
            self.assertEqual(captured["stdin"]["message"]["content"], large_prompt)
            self.assertEqual(captured["settings"]["toolPermission"], "always-proceed")
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["schema_version"], 2)
            self.assertEqual(saved["conversation_id"], "conv-abc-123")
            self.assertEqual(saved["context"], context)

    def test_init_persists_conversation_id_even_if_turn_fails(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stub = _write_stub(
                root,
                """
                import json, sys
                sys.stdin.readline()
                print(json.dumps({"event": "init", "conversation_id": "conv-before-crash"}), flush=True)
                print(json.dumps({"event": "result", "result": {
                    "conversation_id": "conv-before-crash",
                    "status": "ERROR",
                    "response": "",
                    "error": "upstream timeout",
                }}), flush=True)
                sys.exit(1)
                """,
            )
            state_path = root / "state/agy-conversation.json"
            req = AgyCLIRequest(
                prompt="recover",
                output_schema={"type": "object"},
                cwd=root,
                sandbox="full-access",
                model=DEFAULT_AGY_MODEL,
                timeout_seconds=30,
                environment={"HOME": directory},
                settings=full_access_settings(root),
                conversation_id_path=state_path,
                agy_bin=str(stub),
            )
            with self.assertRaisesRegex(AgyCLIError, "upstream timeout"):
                run_agy_request(req)
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["conversation_id"], "conv-before-crash")

    def test_rejects_early_finished_reason_unknown_status_and_bad_outputs(self) -> None:
        cases = [
            (
                "finished_reason",
                {"status": "SUCCESS", "finished_reason": "print_timeout", "structured_output": {"ok": True}},
                0,
                "ended early",
            ),
            (
                "unknown_status",
                {"status": "PARTIAL_NEW_STATE", "structured_output": {"ok": True}},
                0,
                "PARTIAL_NEW_STATE",
            ),
            (
                "nonzero_exit",
                {"status": "SUCCESS", "structured_output": {"ok": True}},
                2,
                "exited with status 2",
            ),
            (
                "non_object_structured_output",
                {"status": "SUCCESS", "structured_output": ["not", "an", "object"]},
                0,
                "not a JSON object",
            ),
        ]
        for label, result_obj, exit_code, pattern in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                stub = _write_stub(
                    root,
                    f"""
                    import json, sys
                    sys.stdin.readline()
                    print(json.dumps({{"event": "result", "result": {result_obj!r}}}), flush=True)
                    sys.exit({exit_code})
                    """,
                )
                req = AgyCLIRequest(
                    prompt="check",
                    output_schema={"type": "object"},
                    cwd=root,
                    sandbox="workspace-write",
                    model=DEFAULT_AGY_MODEL,
                    timeout_seconds=30,
                    environment={"HOME": directory},
                    settings=workspace_write_settings(root),
                    agy_bin=str(stub),
                )
                with self.assertRaisesRegex(AgyCLIError, pattern):
                    run_agy_request(req)

    def test_response_json_fallback_when_structured_output_absent(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stub = _write_stub(
                root,
                """
                import json, sys
                sys.stdin.readline()
                print(json.dumps({"event": "result", "result": {
                    "conversation_id": "conv-text-json",
                    "status": "SUCCESS",
                    "response": '{"status":"no-safe-fix","summary":"ok"}\\n',
                }}), flush=True)
                """,
            )
            req = AgyCLIRequest(
                prompt="check",
                output_schema={"type": "object"},
                cwd=root,
                sandbox="workspace-write",
                model=DEFAULT_AGY_MODEL,
                timeout_seconds=30,
                environment={"HOME": directory},
                settings=workspace_write_settings(root),
                agy_bin=str(stub),
            )
            self.assertEqual(
                run_structured_agy_request(req, max_output_bytes=4096),
                {"status": "no-safe-fix", "summary": "ok"},
            )

    def test_exits_promptly_when_grandchild_holds_stdout_open(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stub = _write_stub(
                root,
                """
                import json, subprocess, sys
                sys.stdin.readline()
                subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"])
                print(json.dumps({"event": "result", "result": {
                    "conversation_id": "conv-bg",
                    "status": "SUCCESS",
                    "structured_output": {"done": True},
                }}), flush=True)
                """,
            )
            req = AgyCLIRequest(
                prompt="check",
                output_schema={"type": "object"},
                cwd=root,
                sandbox="full-access",
                model=DEFAULT_AGY_MODEL,
                timeout_seconds=30,
                environment={"HOME": directory},
                settings=full_access_settings(root),
                agy_bin=str(stub),
            )
            started = time.monotonic()
            result = run_structured_agy_request(req, max_output_bytes=4096)
            elapsed = time.monotonic() - started
            self.assertEqual(result, {"done": True})
            self.assertLess(elapsed, 4.0)

    def test_timeout_kills_hung_process_group(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stub = _write_stub(
                root,
                """
                import sys, time
                sys.stdin.readline()
                time.sleep(30)
                """,
            )
            req = AgyCLIRequest(
                prompt="hang",
                output_schema={"type": "object"},
                cwd=root,
                sandbox="workspace-write",
                model=DEFAULT_AGY_MODEL,
                timeout_seconds=1,
                environment={"HOME": directory},
                settings=workspace_write_settings(root),
                agy_bin=str(stub),
            )
            started = time.monotonic()
            with patch("maa_planner.agy_cli._TIMEOUT_GRACE_SECONDS", 0):
                with self.assertRaisesRegex(AgyCLIError, "timed out after 1 seconds"):
                    run_agy_request(req)
            self.assertLess(time.monotonic() - started, 5.0)

    def test_rejects_unsafe_state_path_and_invalid_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "ws"
            root.mkdir()
            outside = Path(directory) / "escape.json"
            link_dir = root / "linked"
            link_dir.symlink_to(Path(directory))
            for bad_path in (outside, link_dir / "state.json"):
                req = AgyCLIRequest(
                    prompt="check",
                    output_schema={"type": "object"},
                    cwd=root,
                    sandbox="full-access",
                    model=DEFAULT_AGY_MODEL,
                    timeout_seconds=10,
                    environment={"HOME": directory},
                    settings=full_access_settings(root),
                    conversation_id_path=bad_path,
                    agy_bin="/bin/true",
                )
                with self.assertRaises(AgyCLIError):
                    run_agy_request(req)

            with self.assertRaises(AgyCLIError):
                agy_model({"M": "--flag"}, variable="M")
            with self.assertRaises(AgyCLIError):
                agy_effort({"E": "turbo"}, variable="E")
            with self.assertRaises(AgyCLIError):
                agy_environment({})
            with self.assertRaises(AgyCLIError):
                build_agy_argv(
                    AgyCLIRequest(
                        prompt="x",
                        output_schema={"type": "object"},
                        cwd=root,
                        sandbox="full-access",
                        model=DEFAULT_AGY_MODEL,
                        timeout_seconds=10,
                        environment={"HOME": directory},
                        settings=full_access_settings(root),
                        resume_conversation_id="--injected-flag",
                    ),
                    binary="/usr/bin/agy",
                    schema_path=root / "s.json",
                    settings_path=root / "c.json",
                )

    def test_doctor_checks_version_and_authentication_status(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ok_stub = _write_stub(
                root,
                """
                import sys
                if sys.argv[1:] == ["--version"]:
                    print("1.5.30")
                    sys.exit(0)
                if sys.argv[1:] == ["login", "--status"]:
                    print("Signed in as test@example.com (Google OAuth).")
                    sys.exit(0)
                sys.exit(2)
                """,
                name="agy-ok",
            )
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                doctor({"HOME": directory, "MAA_AGY_BIN": str(ok_stub)})
            self.assertIn("agy CLI 1.5.30", out.getvalue())
            self.assertIn("gemini-4-neon-xhigh", out.getvalue())

            unauth_stub = _write_stub(
                root,
                """
                import sys
                if sys.argv[1:] == ["--version"]:
                    print("1.5.30")
                    sys.exit(0)
                print("Not signed in", file=sys.stderr)
                sys.exit(1)
                """,
                name="agy-unauth",
            )
            with self.assertRaisesRegex(AgyCLIError, "no authenticated account"):
                doctor({"HOME": directory, "MAA_AGY_BIN": str(unauth_stub)})


if __name__ == "__main__":
    unittest.main()
