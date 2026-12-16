from __future__ import annotations

import json
import os
import re
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Literal, Mapping, Sequence

from .util import atomic_write_json, canonical_json


class AgyCLIError(RuntimeError):
    pass


DEFAULT_AGY_MODEL = "gemini-4-neon-xhigh"
MAX_PROMPT_BYTES = 1024 * 1024
MAX_OUTPUT_BYTES = 128 * 1024
_MAX_STREAM_LINE_BYTES = 16 * 1024 * 1024
_MAX_STDERR_BYTES = 16 * 1024
_TIMEOUT_GRACE_SECONDS = 30
_MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_CONVERSATION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}")
_EFFORT_VALUES = frozenset({"none", "low", "medium", "high", "xhigh", "max"})

# Preserve only what headless Antigravity CLI needs for saved Google OAuth,
# optional Gemini/Vertex auth, XDG paths, locale, and HTTPS proxy settings.
_PASSTHROUGH_ENV = frozenset(
    {
        "ALL_PROXY",
        "GEMINI_API_KEY",
        "GOOGLE_CLOUD_LOCATION",
        "GOOGLE_CLOUD_PROJECT",
        "GOOGLE_GENAI_USE_ENTERPRISE",
        "GOOGLE_GENAI_USE_VERTEXAI",
        "HOME",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "LANG",
        "LC_ALL",
        "LOGNAME",
        "MAA_AGY_BIN",
        "NO_PROXY",
        "PATH",
        "SSL_CERT_FILE",
        "USER",
        "XDG_CACHE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "all_proxy",
        "https_proxy",
        "http_proxy",
        "no_proxy",
    }
)


SandboxName = Literal["workspace-write", "full-access"]


@dataclass(frozen=True, slots=True)
class AgyCLIRequest:
    prompt: str
    output_schema: dict[str, Any]
    cwd: Path
    sandbox: SandboxName
    model: str
    timeout_seconds: int
    environment: dict[str, str]
    settings: dict[str, Any]
    effort: str | None = None
    resume_conversation_id: str | None = None
    conversation_id_path: Path | None = None
    conversation_state_context: dict[str, str] | None = None
    agy_bin: str | None = None


AgyCLIRunner = Callable[[AgyCLIRequest], str]


def agy_model(
    environ: Mapping[str, str],
    *,
    variable: str,
    default: str = DEFAULT_AGY_MODEL,
) -> str:
    model = environ.get(variable) or default
    if not _MODEL_RE.fullmatch(model):
        raise AgyCLIError(f"{variable} is invalid")
    return model


def agy_effort(environ: Mapping[str, str], *, variable: str) -> str | None:
    effort = environ.get(variable) or None
    if effort is not None and effort not in _EFFORT_VALUES:
        raise AgyCLIError(f"{variable} is invalid")
    return effort


def agy_environment(environ: Mapping[str, str]) -> dict[str, str]:
    result = {
        key: value
        for key, value in environ.items()
        if key in _PASSTHROUGH_ENV and isinstance(value, str)
    }
    if not result.get("HOME"):
        raise AgyCLIError("HOME is required for saved Antigravity CLI authentication")
    result["NO_COLOR"] = "1"
    result["AGY_CLI_GRAPHICS"] = "off"
    result["AGY_CLI_OSC94"] = "off"
    return result


def full_access_settings(cwd: Path) -> dict[str, Any]:
    return {
        "allowNonWorkspaceAccess": True,
        "artifactReviewPolicy": "always-proceed",
        "enableTerminalSandbox": False,
        "notifications": False,
        "permissions": {
            "allow": [],
            "ask": [],
            "deny": ["mcp(*)"],
        },
        "toolPermission": "always-proceed",
        "trustedWorkspaces": [str(cwd.resolve())],
    }


def workspace_write_settings(cwd: Path) -> dict[str, Any]:
    return {
        "agentMode": "accept-edits",
        "allowNonWorkspaceAccess": False,
        "artifactReviewPolicy": "always-proceed",
        "enableTerminalSandbox": True,
        "notifications": False,
        "permissions": {
            "allow": [],
            "ask": [],
            "deny": ["mcp(*)", "read_url(*)", "execute_url(*)"],
        },
        "toolPermission": "proceed-in-sandbox",
        "trustedWorkspaces": [str(cwd.resolve())],
    }


def resolve_agy_binary(
    environ: Mapping[str, str], *, explicit: str | None = None
) -> str:
    configured = explicit or environ.get("MAA_AGY_BIN") or None
    if configured is not None:
        if not configured or "\x00" in configured:
            raise AgyCLIError("MAA_AGY_BIN is invalid")
        candidate = Path(configured)
        if not candidate.is_file() or not os.access(candidate, os.X_OK):
            raise AgyCLIError(f"Antigravity CLI binary is not executable: {configured}")
        return str(candidate)

    found = shutil.which("agy", path=environ.get("PATH"))
    if found:
        return found
    fallback = Path("/usr/bin/agy")
    if fallback.is_file() and os.access(fallback, os.X_OK):
        return str(fallback)
    raise AgyCLIError("Antigravity CLI (agy) was not found on PATH")


def validate_conversation_id(value: str) -> str:
    if not isinstance(value, str) or not _CONVERSATION_ID_RE.fullmatch(value):
        raise AgyCLIError("Antigravity conversation ID is invalid")
    return value


def _validate_state_path(cwd: Path, path: Path) -> Path:
    if path.is_symlink():
        raise AgyCLIError("Antigravity conversation state path is a symlink")
    root = cwd.resolve()
    try:
        resolved = path.resolve(strict=False)
        resolved.parent.resolve(strict=False).relative_to(root)
    except (OSError, ValueError) as exc:
        raise AgyCLIError(
            "Antigravity conversation state path is outside its workspace"
        ) from exc
    raw = path if path.is_absolute() else cwd / path
    for base in (cwd, root):
        try:
            rel = raw.relative_to(base)
        except ValueError:
            continue
        cursor = base
        for part in rel.parts:
            cursor = cursor / part
            if cursor.is_symlink():
                raise AgyCLIError(
                    "Antigravity conversation state directory traverses a symlink"
                )
        break
    return resolved


def _persist_conversation_id(request: AgyCLIRequest, conversation_id: str) -> None:
    if request.conversation_id_path is None:
        return
    valid_id = validate_conversation_id(conversation_id)
    state_path = _validate_state_path(request.cwd, request.conversation_id_path)
    state_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(state_path.parent, 0o700)
    state: dict[str, Any] = {
        "schema_version": 2,
        "conversation_id": valid_id,
    }
    if request.conversation_state_context is not None:
        state["context"] = dict(request.conversation_state_context)
    atomic_write_json(state_path, state)


def build_agy_argv(
    request: AgyCLIRequest,
    *,
    binary: str,
    schema_path: Path,
    settings_path: Path,
) -> list[str]:
    if not isinstance(request.model, str) or not _MODEL_RE.fullmatch(request.model):
        raise AgyCLIError("Antigravity model identifier is invalid")
    if request.effort is not None and request.effort not in _EFFORT_VALUES:
        raise AgyCLIError("Antigravity reasoning effort is invalid")
    if not isinstance(request.timeout_seconds, int) or isinstance(
        request.timeout_seconds, bool
    ) or request.timeout_seconds < 1:
        raise AgyCLIError("Antigravity timeout_seconds must be a positive integer")
    argv = [
        binary,
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--model",
        request.model,
        "--json-schema",
        str(schema_path),
        "--settings",
        str(settings_path),
        "--disable-slash-commands",
        "--print-timeout",
        f"{request.timeout_seconds}s",
    ]
    if request.effort is not None:
        argv.extend(["--effort", request.effort])
    if request.sandbox == "full-access":
        argv.append("--dangerously-skip-permissions")
    elif request.sandbox == "workspace-write":
        argv.extend(["--mode", "accept-edits", "--sandbox"])
    else:
        raise AgyCLIError(f"unsupported Antigravity sandbox mode: {request.sandbox}")
    if request.resume_conversation_id is not None:
        argv.extend(
            ["--conversation", validate_conversation_id(request.resume_conversation_id)]
        )
    return argv


def _terminate_process_group(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


def _write_stdin(stream: Any, payload: bytes) -> None:
    try:
        stream.write(payload)
        stream.flush()
    except BrokenPipeError:
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass


def _drain_stderr(stream: Any, sink: bytearray) -> None:
    try:
        while True:
            chunk = stream.read(4096)
            if not chunk:
                break
            sink.extend(chunk)
            if len(sink) > _MAX_STDERR_BYTES:
                del sink[: len(sink) - _MAX_STDERR_BYTES]
    finally:
        try:
            stream.close()
        except OSError:
            pass


def _handle_stream_line(
    raw_line: bytes,
    request: AgyCLIRequest,
    saved_id: list[str | None],
) -> dict[str, Any] | None:
    stripped = raw_line.strip()
    if not stripped:
        return None
    try:
        event = json.loads(stripped.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AgyCLIError("Antigravity stream-json emitted invalid JSON") from exc
    if not isinstance(event, dict):
        raise AgyCLIError("Antigravity stream-json event is not a JSON object")
    kind = event.get("event")
    if kind == "init":
        conv_id = event.get("conversation_id")
        if isinstance(conv_id, str) and conv_id:
            _persist_conversation_id(request, conv_id)
            saved_id[0] = conv_id
        return None
    if kind == "result":
        result = event.get("result")
        if not isinstance(result, dict):
            raise AgyCLIError("Antigravity result event payload is invalid")
        conv_id = result.get("conversation_id")
        if isinstance(conv_id, str) and conv_id and conv_id != saved_id[0]:
            _persist_conversation_id(request, conv_id)
            saved_id[0] = conv_id
        return result
    # Forward-compatible: ignore known intermediate events (e.g. step_update)
    # and any future non-terminal event types.
    return None


def _extract_result_response(
    terminal_result: dict[str, Any] | None,
    *,
    returncode: int,
    stderr_tail: str,
) -> str:
    suffix = f": {stderr_tail}" if stderr_tail else ""
    if terminal_result is None:
        raise AgyCLIError(
            f"Antigravity CLI exited {returncode} without a terminal result{suffix}"
        )
    status = terminal_result.get("status")
    if status != "SUCCESS":
        error_detail = str(terminal_result.get("error") or "").strip()[-4000:]
        detail = error_detail or stderr_tail
        detail_suffix = f": {detail}" if detail else ""
        raise AgyCLIError(
            f"Antigravity CLI failed with status {status!r}{detail_suffix}"
        )
    finished_reason = terminal_result.get("finished_reason")
    if finished_reason:
        raise AgyCLIError(
            f"Antigravity CLI turn ended early ({finished_reason}){suffix}"
        )
    if returncode != 0:
        raise AgyCLIError(f"Antigravity CLI exited with status {returncode}{suffix}")

    if "structured_output" in terminal_result and terminal_result["structured_output"] is not None:
        structured = terminal_result["structured_output"]
        if not isinstance(structured, dict):
            raise AgyCLIError("Antigravity structured_output is not a JSON object")
        return canonical_json(structured).decode("utf-8")

    response = terminal_result.get("response")
    if not isinstance(response, str) or not response.strip():
        raise AgyCLIError("Antigravity CLI returned no structured output")
    return response


def run_agy_request(request: AgyCLIRequest) -> str:
    """Run one bounded headless Antigravity CLI turn using stream-json."""

    prompt_bytes = request.prompt.encode("utf-8")
    if len(prompt_bytes) > MAX_PROMPT_BYTES:
        raise AgyCLIError("Antigravity prompt exceeds the adapter input limit")
    if request.conversation_id_path is not None:
        _validate_state_path(request.cwd, request.conversation_id_path)
    binary = resolve_agy_binary(request.environment, explicit=request.agy_bin)
    payload = (
        json.dumps(
            {"event": "user", "message": {"content": request.prompt}},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        + b"\n"
    )

    with tempfile.TemporaryDirectory(prefix="zootd-agy-") as raw_temp:
        temp_dir = Path(raw_temp)
        temp_dir.chmod(0o700)
        schema_path = temp_dir / "schema.json"
        settings_path = temp_dir / "settings.json"
        schema_path.write_bytes(canonical_json(request.output_schema) + b"\n")
        schema_path.chmod(0o600)
        settings_path.write_bytes(canonical_json(request.settings) + b"\n")
        settings_path.chmod(0o600)
        argv = build_agy_argv(
            request,
            binary=binary,
            schema_path=schema_path,
            settings_path=settings_path,
        )
        try:
            proc = subprocess.Popen(
                argv,
                cwd=str(request.cwd),
                env=dict(request.environment),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
                close_fds=True,
            )
        except OSError as exc:
            raise AgyCLIError(f"Antigravity CLI invocation failed: {exc}") from exc

        assert proc.stdin is not None
        assert proc.stdout is not None
        assert proc.stderr is not None

        stderr_buf = bytearray()
        writer = threading.Thread(
            target=_write_stdin, args=(proc.stdin, payload), daemon=True
        )
        err_reader = threading.Thread(
            target=_drain_stderr, args=(proc.stderr, stderr_buf), daemon=True
        )
        writer.start()
        err_reader.start()

        deadline = time.monotonic() + request.timeout_seconds + _TIMEOUT_GRACE_SECONDS
        terminal_result: dict[str, Any] | None = None
        saved_id: list[str | None] = [request.resume_conversation_id]
        buffer = bytearray()
        oversized_line = False

        try:
            stdout_fd = proc.stdout.fileno()
            with selectors.DefaultSelector() as selector:
                selector.register(stdout_fd, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        _terminate_process_group(proc)
                        raise AgyCLIError(
                            f"Antigravity CLI turn timed out after {request.timeout_seconds} seconds"
                        )
                    events = selector.select(timeout=min(remaining, 0.5))
                    if not events:
                        if proc.poll() is not None:
                            if not selector.select(timeout=0.05):
                                break
                        else:
                            continue
                    chunk = os.read(stdout_fd, 65536)
                    if not chunk:
                        break
                    buffer.extend(chunk)
                    while True:
                        newline = buffer.find(b"\n")
                        if newline == -1:
                            if len(buffer) > _MAX_STREAM_LINE_BYTES:
                                oversized_line = True
                                buffer.clear()
                            break
                        line = bytes(buffer[:newline])
                        del buffer[: newline + 1]
                        if oversized_line:
                            oversized_line = False
                            continue
                        result = _handle_stream_line(line, request, saved_id)
                        if result is not None:
                            terminal_result = result
                if buffer and not oversized_line:
                    result = _handle_stream_line(bytes(buffer), request, saved_id)
                    if result is not None:
                        terminal_result = result
            remaining_wait = max(0.1, deadline - time.monotonic())
            try:
                returncode = proc.wait(timeout=remaining_wait)
            except subprocess.TimeoutExpired as exc:
                _terminate_process_group(proc)
                raise AgyCLIError(
                    f"Antigravity CLI turn timed out after {request.timeout_seconds} seconds"
                ) from exc
        except AgyCLIError:
            _terminate_process_group(proc)
            raise
        except Exception as exc:
            _terminate_process_group(proc)
            detail = str(exc).strip()[-4000:]
            suffix = f": {detail}" if detail else ""
            raise AgyCLIError(f"Antigravity CLI invocation failed{suffix}") from exc
        finally:
            try:
                proc.stdout.close()
            except OSError:
                pass
            _terminate_process_group(proc)
            writer.join(timeout=2)
            err_reader.join(timeout=2)

        stderr_tail = stderr_buf.decode("utf-8", errors="replace").strip()[-4000:]
        return _extract_result_response(
            terminal_result, returncode=returncode, stderr_tail=stderr_tail
        )


def parse_structured_response(
    response: str, *, max_output_bytes: int
) -> dict[str, Any]:
    if not isinstance(response, str):
        raise AgyCLIError("Antigravity CLI final response is not text")
    encoded = response.encode("utf-8")
    if len(encoded) > max_output_bytes:
        raise AgyCLIError("Antigravity CLI output exceeds the adapter limit")
    try:
        value = json.loads(response)
    except json.JSONDecodeError as exc:
        raise AgyCLIError("Antigravity CLI did not return one JSON object") from exc
    if not isinstance(value, dict):
        raise AgyCLIError("Antigravity CLI output is not a JSON object")
    return value


def run_structured_agy_request(
    request: AgyCLIRequest,
    *,
    max_output_bytes: int,
    agy_runner: AgyCLIRunner | None = None,
) -> dict[str, Any]:
    runner = run_agy_request if agy_runner is None else agy_runner
    try:
        response = runner(request)
    except AgyCLIError:
        raise
    except Exception as exc:
        detail = str(exc).strip()[-4000:]
        suffix = f": {detail}" if detail else ""
        raise AgyCLIError(f"Antigravity CLI invocation failed{suffix}") from exc
    return parse_structured_response(response, max_output_bytes=max_output_bytes)


def doctor(environ: Mapping[str, str] | None = None) -> None:
    source_env = os.environ if environ is None else environ
    environment = agy_environment(source_env)
    binary = resolve_agy_binary(environment)
    try:
        version_proc = subprocess.run(
            (binary, "--version"),
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AgyCLIError(f"Antigravity CLI version check failed: {exc}") from exc
    if version_proc.returncode != 0:
        detail = version_proc.stderr.decode("utf-8", errors="replace").strip()[-2000:]
        suffix = f": {detail}" if detail else ""
        raise AgyCLIError(f"Antigravity CLI version check failed{suffix}")
    version = version_proc.stdout.decode("utf-8", errors="replace").strip() or "unknown"

    try:
        auth_proc = subprocess.run(
            (binary, "login", "--status"),
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AgyCLIError(f"Antigravity CLI authentication check failed: {exc}") from exc
    if auth_proc.returncode != 0:
        detail = (
            auth_proc.stderr.decode("utf-8", errors="replace").strip()
            or auth_proc.stdout.decode("utf-8", errors="replace").strip()
        )[-2000:]
        suffix = f": {detail}" if detail else ""
        raise AgyCLIError(f"Antigravity CLI has no authenticated account{suffix}")
    print(f"agy CLI {version}; authentication available (default model: {DEFAULT_AGY_MODEL})")


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments != ["doctor"]:
        print("usage: python -m maa_planner.agy_cli doctor", file=sys.stderr)
        return 2
    try:
        doctor()
    except AgyCLIError as exc:
        print(f"zootd-agy-cli: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
