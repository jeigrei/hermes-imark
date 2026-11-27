"""Tests for hermes-imark plugin registration, schemas, tools, hooks, and surface gates."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from typing import Any, Callable
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import __init__ as imark_plugin  # noqa: E402
import schemas  # noqa: E402
import tools  # noqa: E402

_ORIG_SUBPROCESS_RUN = subprocess.run
_ORIG_SUBPROCESS_POPEN = subprocess.Popen
_GUARD_PATCHES: list[Any] = []


def _guarded_subprocess_call(orig: Callable[..., Any], fn_name: str) -> Callable[..., Any]:
    def _wrapper(*args: Any, **kwargs: Any) -> Any:
        cmd = args[0] if args else kwargs.get("args")
        head = ""
        if isinstance(cmd, (list, tuple)) and cmd:
            head = os.path.basename(str(cmd[0]))
        elif isinstance(cmd, str):
            head = os.path.basename(cmd.split()[0]) if cmd.strip() else ""
        if head in {"open", "osascript"}:
            raise AssertionError(f"Unmocked {fn_name} invocation of {cmd!r} in headless test")
        return orig(*args, **kwargs)

    return _wrapper


def setUpModule() -> None:
    p_run = mock.patch(
        "subprocess.run",
        side_effect=_guarded_subprocess_call(_ORIG_SUBPROCESS_RUN, "subprocess.run"),
    )
    p_popen = mock.patch(
        "subprocess.Popen",
        side_effect=_guarded_subprocess_call(_ORIG_SUBPROCESS_POPEN, "subprocess.Popen"),
    )
    p_run.start()
    p_popen.start()
    _GUARD_PATCHES.extend([p_run, p_popen])


def tearDownModule() -> None:
    while _GUARD_PATCHES:
        _GUARD_PATCHES.pop().stop()


class FakePluginContext:
    """In-memory PluginContext double for isolated plugin tests."""

    def __init__(
        self,
        *,
        surface: str = "desktop",
        cron: object = None,
        cwd: str = "",
        config: dict[str, object] | None = None,
        raise_surface: bool = False,
    ) -> None:
        self.surface = surface
        self.cron = cron
        self.cwd = cwd
        self.config = dict(config or {})
        self.raise_surface = raise_surface

        self.tools: dict[str, dict[str, Any]] = {}
        self.commands: dict[str, dict[str, Any]] = {}
        self.hooks: dict[str, list[Callable[..., Any]]] = {}
        self.skills: dict[str, Path] = {}
        self.config_writes: list[tuple[str, object]] = []
        self.injected_messages: list[tuple[str, dict[str, object]]] = []

    def register_tool(
        self,
        *,
        name: str,
        toolset: str,
        schema: dict,
        handler: Callable[..., Any],
        **kwargs: object,
    ) -> None:
        self.tools[name] = {
            "toolset": toolset,
            "schema": schema,
            "handler": handler,
            **kwargs,
        }

    def register_command(
        self,
        name: str,
        handler: Callable[..., Any],
        description: str = "",
        args_hint: str = "",
        **kwargs: object,
    ) -> None:
        self.commands[name] = {
            "handler": handler,
            "description": description,
            "args_hint": args_hint,
            **kwargs,
        }

    def register_hook(self, hook_name: str, callback: Callable[..., Any], **kwargs: object) -> None:
        self.hooks.setdefault(hook_name, []).append(callback)

    def register_skill(self, name: str, path: Path, **kwargs: object) -> None:
        self.skills[name] = Path(path)

    def get_config(self, key: str, default: object = None) -> object:
        return self.config.get(key, default)

    def set_config(self, key: str, value: object) -> None:
        self.config_writes.append((key, value))

    def current_cron_execution(self) -> object:
        return self.cron

    def session_surface(self) -> str:
        if self.raise_surface:
            raise RuntimeError("surface unavailable")
        return self.surface

    def session_cwd(self) -> str:
        return self.cwd

    def inject_message(self, content: str, **kwargs: object) -> bool:
        self.injected_messages.append((content, kwargs))
        return True


def _build_hermes_stubs(
    hermes_home: Path,
    events: list[tuple[str, str, dict[str, Any]]],
    blocked_paths: set[str],
    subagent_parent: list[object | None],
) -> dict[str, types.ModuleType]:
    agent_pkg = types.ModuleType("agent")
    file_safety_mod = types.ModuleType("agent.file_safety")

    def get_read_block_error(path: str) -> str | None:
        if path in blocked_paths or os.path.basename(path) == ".env" or "/.ssh/" in path or "/.hermes/.env" in path:
            return f"Access denied: {path} is protected"
        return None

    def get_write_denied_error(path: str, *, verb: str = "Write", entry: bool = False) -> str | None:
        if path in blocked_paths or os.path.basename(path) == ".env" or "/.ssh/" in path or "/.hermes/.env" in path:
            return f"{verb} denied: {path} is protected"
        return None

    file_safety_mod.get_read_block_error = get_read_block_error  # type: ignore[attr-defined]
    file_safety_mod.get_write_denied_error = get_write_denied_error  # type: ignore[attr-defined]

    subagent_mod = types.ModuleType("agent.subagent_lifecycle")
    subagent_mod.get_active_subagent_parent = lambda: subagent_parent[0]  # type: ignore[attr-defined]

    runtime_cwd_mod = types.ModuleType("agent.runtime_cwd")
    runtime_cwd_mod.resolve_agent_cwd = lambda: Path.cwd()  # type: ignore[attr-defined]

    agent_pkg.file_safety = file_safety_mod  # type: ignore[attr-defined]
    agent_pkg.subagent_lifecycle = subagent_mod  # type: ignore[attr-defined]
    agent_pkg.runtime_cwd = runtime_cwd_mod  # type: ignore[attr-defined]

    gateway_pkg = types.ModuleType("gateway")
    session_ctx_mod = types.ModuleType("gateway.session_context")
    session_ctx_mod.get_session_env = lambda name, default="": os.environ.get(name, default)  # type: ignore[attr-defined]
    gateway_pkg.session_context = session_ctx_mod  # type: ignore[attr-defined]

    plugins_pkg = types.ModuleType("plugins")
    plugin_storage_mod = types.ModuleType("plugins.plugin_storage")

    def plugin_data_dir(name: str) -> Path:
        root = hermes_home / "plugin-data" / name
        root.mkdir(parents=True, exist_ok=True)
        return root

    plugin_storage_mod.plugin_data_dir = plugin_data_dir  # type: ignore[attr-defined]
    plugins_pkg.plugin_storage = plugin_storage_mod  # type: ignore[attr-defined]

    hermes_cli_pkg = types.ModuleType("hermes_cli")
    plugin_events_mod = types.ModuleType("hermes_cli.plugin_events")

    def broadcast_plugin_event(plugin_id: str, event: str, payload: dict[str, Any] | None = None) -> None:
        events.append((plugin_id, event, dict(payload or {})))

    plugin_events_mod.broadcast_plugin_event = broadcast_plugin_event  # type: ignore[attr-defined]
    hermes_cli_pkg.plugin_events = plugin_events_mod  # type: ignore[attr-defined]

    return {
        "agent": agent_pkg,
        "agent.file_safety": file_safety_mod,
        "agent.subagent_lifecycle": subagent_mod,
        "agent.runtime_cwd": runtime_cwd_mod,
        "gateway": gateway_pkg,
        "gateway.session_context": session_ctx_mod,
        "plugins": plugins_pkg,
        "plugins.plugin_storage": plugin_storage_mod,
        "hermes_cli": hermes_cli_pkg,
        "hermes_cli.plugin_events": plugin_events_mod,
    }


class PluginToolsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.hermes_home = self.root / "hermes_home"
        self.hermes_home.mkdir(parents=True, exist_ok=True)
        self.pending_dir = self.root / "pending"
        self.pending_dir.mkdir(parents=True, exist_ok=True)
        self.work_dir = self.root / "workspace"
        self.work_dir.mkdir(parents=True, exist_ok=True)

        self.doc = self.work_dir / "PLAN.md"
        self.doc.write_text(
            "# Plan\n\nFirst paragraph to review.\n\n"
            '<!-- imark quote="First paragraph" by="reviewer" at="2026-11-26T10:00:00Z"\n'
            "Clarify the batch size.\n"
            "-->\n\n"
            "Second paragraph.\n\n"
            '<!-- imark quote="Second paragraph" by="reviewer" at="2026-11-26T10:01:00Z" resolved="2026-11-26"\n'
            "Already handled.\n"
            "-->\n",
            encoding="utf-8",
        )

        self.events: list[tuple[str, str, dict[str, Any]]] = []
        self.blocked_paths: set[str] = set()
        self.subagent_parent: list[object | None] = [
            types.SimpleNamespace(platform="cli", _delegate_depth=0)
        ]
        stubs = _build_hermes_stubs(
            self.hermes_home,
            self.events,
            self.blocked_paths,
            self.subagent_parent,
        )

        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "HERMES_HOME": str(self.hermes_home),
                "IMARK_PENDING_DIR": str(self.pending_dir),
                "HERMES_SINGLE_QUERY_SESSION": "",
                "HERMES_KANBAN_TASK": "",
            },
        )
        self._modules_patch = mock.patch.dict(sys.modules, stubs)
        self._env_patch.start()
        self._modules_patch.start()
        tools.bind_context(None)

    def tearDown(self) -> None:
        tools.bind_context(None)
        self._modules_patch.stop()
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_registration_schemas_commands_hooks_and_skill(self) -> None:
        ctx = FakePluginContext(surface="desktop", cwd=str(self.work_dir))
        imark_plugin.register(ctx)

        self.assertEqual(
            set(ctx.tools.keys()),
            {"imark_open", "imark_review", "imark_notes", "imark_resolve"},
        )
        self.assertEqual(set(ctx.commands.keys()), {"imark", "imark-review", "imark-notes"})
        self.assertIn("post_tool_call", ctx.hooks)
        self.assertEqual(len(ctx.hooks["post_tool_call"]), 1)
        self.assertIn("imark-comments", ctx.skills)
        skill_path = ctx.skills["imark-comments"]
        self.assertTrue(skill_path.exists())
        skill_text = skill_path.read_text(encoding="utf-8")
        self.assertIn("Never delete user notes", skill_text)
        self.assertIn("Ask on orphans", skill_text)
        self.assertIn("::imark{", skill_text)
        self.assertIn("absolute or `~/` path", skill_text)
        self.assertNotIn('::imark{file="PLAN.md"}', skill_text)

        self.assertEqual(ctx.config_writes, [])

        for name, spec in (
            ("imark_open", schemas.IMARK_OPEN),
            ("imark_review", schemas.IMARK_REVIEW),
            ("imark_notes", schemas.IMARK_NOTES),
            ("imark_resolve", schemas.IMARK_RESOLVE),
        ):
            self.assertEqual(spec["name"], name)
            params = spec["parameters"]
            self.assertEqual(params["type"], "object")
            self.assertFalse(params["additionalProperties"])
            self.assertIsInstance(params["required"], list)

        self.assertEqual(schemas.IMARK_OPEN["parameters"]["properties"]["target"]["default"], "auto")
        self.assertEqual(schemas.IMARK_REVIEW["parameters"]["properties"]["wait"]["default"], False)
        self.assertEqual(schemas.IMARK_REVIEW["parameters"]["properties"]["timeout_s"]["default"], 360)
        self.assertEqual(schemas.IMARK_REVIEW["parameters"]["properties"]["timeout_s"]["maximum"], 390)
        self.assertEqual(schemas.IMARK_NOTES["parameters"]["properties"]["include_resolved"]["default"], False)
        self.assertEqual(schemas.IMARK_NOTES["parameters"]["properties"]["format"]["default"], "markdown")

    def test_desktop_open_and_async_review_broadcast_events(self) -> None:
        ctx = FakePluginContext(surface="desktop", cwd=str(self.work_dir))
        imark_plugin.register(ctx)

        open_res = json.loads(
            ctx.tools["imark_open"]["handler"]({"path": "PLAN.md", "line": 3})
        )
        review_res = json.loads(
            ctx.tools["imark_review"]["handler"](
                {"paths": ["PLAN.md"]},
                conversation_id="conv-123",
            )
        )

        self.assertTrue(open_res["ok"])
        self.assertEqual(open_res["target"], "pane")
        self.assertEqual(open_res["path"], str(self.doc.resolve()))
        self.assertEqual(open_res["line"], 3)

        self.assertTrue(review_res["ok"])
        self.assertEqual(review_res["status"], "awaiting_reviewer")
        self.assertEqual(review_res["target"], "pane")
        self.assertIn("END YOUR TURN", review_res["instruction"])
        self.assertFalse(review_res["ephemeral"])

        self.assertEqual(len(self.events), 2)
        self.assertEqual(self.events[0][0:2], ("imark", "file.opened"))
        self.assertEqual(self.events[0][2]["line"], 3)
        self.assertEqual(self.events[1][0:2], ("imark", "review.opened"))
        self.assertEqual(self.events[1][2]["session_id"], "conv-123")

    def test_denied_sensitive_path_and_extension_for_all_tools(self) -> None:
        ctx = FakePluginContext(surface="desktop", cwd=str(self.work_dir))
        imark_plugin.register(ctx)

        txt_file = self.work_dir / "notes.txt"
        txt_file.write_text("plain text", encoding="utf-8")
        secret_md = self.work_dir / "secret.md"
        secret_md.write_text("secret", encoding="utf-8")
        self.blocked_paths.add(str(secret_md.resolve()))

        with mock.patch("tools.subprocess.run") as mock_run:
            for bad_path in (
                str(txt_file),
                str(secret_md),
                str(Path.home() / ".ssh" / "id_rsa"),
                str(Path.home() / ".hermes" / ".env"),
            ):
                r_open = json.loads(tools.imark_open({"path": bad_path}, ctx=ctx))
                r_rev = json.loads(tools.imark_review({"paths": [bad_path]}, ctx=ctx))
                r_notes = json.loads(tools.imark_notes({"path": bad_path}, ctx=ctx))
                r_res = json.loads(tools.imark_resolve({"path": bad_path, "lines": [1]}, ctx=ctx))
                for r in (r_open, r_rev, r_notes, r_res):
                    self.assertFalse(r["ok"])
                    self.assertEqual(r["error"], "safety_denied")
            mock_run.assert_not_called()

    def test_cron_subagent_messaging_and_unknown_surfaces_fail_closed(self) -> None:
        blocked_contexts = [
            FakePluginContext(surface="desktop", cron={"job_id": "cron-1"}, cwd=str(self.work_dir)),
            FakePluginContext(surface="telegram", cwd=str(self.work_dir)),
            FakePluginContext(surface="discord", cwd=str(self.work_dir)),
            FakePluginContext(surface="slack", cwd=str(self.work_dir)),
            FakePluginContext(surface="", cwd=str(self.work_dir)),
            FakePluginContext(surface="unknown", cwd=str(self.work_dir)),
            FakePluginContext(surface="desktop", cwd=str(self.work_dir), raise_surface=True),
        ]

        with mock.patch("tools.subprocess.run") as mock_run:
            for bctx in blocked_contexts:
                r_open = json.loads(tools.imark_open({"path": str(self.doc)}, ctx=bctx))
                r_rev = json.loads(tools.imark_review({"paths": [str(self.doc)], "wait": True}, ctx=bctx))
                self.assertFalse(r_open["ok"])
                self.assertEqual(r_open["error"], "interactive_surface_required")
                self.assertFalse(r_rev["ok"])
                self.assertEqual(r_rev["error"], "interactive_surface_required")

            r_none = json.loads(tools.imark_open({"path": str(self.doc)}, ctx=None))
            self.assertFalse(r_none["ok"])
            self.assertEqual(r_none["error"], "interactive_surface_required")

            desktop_ctx = FakePluginContext(surface="desktop", cwd=str(self.work_dir))
            for child_agent in (
                types.SimpleNamespace(platform="subagent", _delegate_depth=0),
                types.SimpleNamespace(platform="cli", _delegate_depth=1),
            ):
                self.subagent_parent[0] = child_agent
                try:
                    r_sub_open = json.loads(tools.imark_open({"path": str(self.doc)}, ctx=desktop_ctx))
                    r_sub_rev = json.loads(tools.imark_review({"paths": [str(self.doc)]}, ctx=desktop_ctx))
                    self.assertFalse(r_sub_open["ok"])
                    self.assertEqual(r_sub_open["error"], "interactive_surface_required")
                    self.assertFalse(r_sub_rev["ok"])
                    self.assertEqual(r_sub_rev["error"], "interactive_surface_required")
                finally:
                    self.subagent_parent[0] = types.SimpleNamespace(platform="cli", _delegate_depth=0)

            with mock.patch.dict(os.environ, {"HERMES_SINGLE_QUERY_SESSION": "1"}):
                r_sq = json.loads(tools.imark_open({"path": str(self.doc)}, ctx=desktop_ctx))
                self.assertFalse(r_sq["ok"])
                self.assertEqual(r_sq["error"], "interactive_surface_required")

            with mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": "t_37299ff2"}):
                r_kb = json.loads(tools.imark_review({"paths": [str(self.doc)]}, ctx=desktop_ctx))
                self.assertFalse(r_kb["ok"])
                self.assertEqual(r_kb["error"], "interactive_surface_required")

            mock_run.assert_not_called()

        self.assertEqual(list(self.pending_dir.iterdir()), [])

    def test_mac_open_argv_mocked_and_missing_app_and_non_mac(self) -> None:
        cli_ctx = FakePluginContext(surface="cli", cwd=str(self.work_dir))

        fake_proc = mock.Mock(returncode=0, stderr="", stdout="")
        with (
            mock.patch.object(tools.sys, "platform", "darwin"),
            mock.patch.object(tools, "_is_imark_app_installed", return_value=True),
            mock.patch("tools.subprocess.run", return_value=fake_proc) as mock_run,
        ):
            res = json.loads(tools.imark_open({"path": "PLAN.md"}, ctx=cli_ctx))

        self.assertTrue(res["ok"])
        self.assertEqual(res["target"], "app")
        mock_run.assert_called_once_with(
            ["/usr/bin/open", "-a", "Imark", str(self.doc.resolve())],
            check=False,
            capture_output=True,
            text=True,
        )

        with (
            mock.patch.object(tools.sys, "platform", "darwin"),
            mock.patch.object(tools, "_is_imark_app_installed", return_value=False),
            mock.patch("tools.subprocess.run") as mock_run,
        ):
            r_open = json.loads(tools.imark_open({"path": "PLAN.md"}, ctx=cli_ctx))
            r_rev = json.loads(tools.imark_review({"paths": ["PLAN.md"]}, ctx=cli_ctx))
            mock_run.assert_not_called()

        self.assertFalse(r_open["ok"])
        self.assertEqual(r_open["error"], "app_not_found")
        self.assertFalse(r_rev["ok"])
        self.assertEqual(r_rev["error"], "app_not_found")
        self.assertEqual(list(self.pending_dir.iterdir()), [])

        with (
            mock.patch.object(tools.sys, "platform", "linux"),
            mock.patch("tools.subprocess.run") as mock_run,
        ):
            r_linux = json.loads(tools.imark_open({"path": "PLAN.md"}, ctx=cli_ctx))
            mock_run.assert_not_called()
        self.assertFalse(r_linux["ok"])
        self.assertEqual(r_linux["error"], "platform_unsupported")

        r_pane = json.loads(tools.imark_open({"path": "PLAN.md", "target": "pane"}, ctx=cli_ctx))
        self.assertFalse(r_pane["ok"])
        self.assertEqual(r_pane["error"], "pane_unavailable")

    def test_cli_review_bounded_wait_timeout_reports_pending_without_inject(self) -> None:
        cli_ctx = FakePluginContext(surface="cli", cwd=str(self.work_dir))
        fake_proc = mock.Mock(returncode=0, stderr="", stdout="")
        t = [0.0]

        def fake_clock() -> float:
            return t[0]

        def fake_sleep(dt: float) -> None:
            t[0] += dt

        with (
            mock.patch.object(tools.sys, "platform", "darwin"),
            mock.patch.object(tools, "_is_imark_app_installed", return_value=True),
            mock.patch("tools.subprocess.run", return_value=fake_proc),
        ):
            # Omitting 'wait' on CLI/TUI still performs bounded wait (never awaiting_reviewer).
            res = json.loads(
                tools.imark_review(
                    {"paths": ["PLAN.md"], "timeout_s": 999},
                    ctx=cli_ctx,
                    _clock=fake_clock,
                    _sleep_fn=fake_sleep,
                    _poll_s=100.0,
                )
            )

        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "pending")
        self.assertEqual(res["timeout_s"], 390.0)
        self.assertIn("paths=", res["message"])
        self.assertIn(res["file"], res["message"])
        self.assertEqual(cli_ctx.injected_messages, [])

        bad_wait = json.loads(
            tools.imark_review({"paths": ["PLAN.md"], "wait": "false"}, ctx=cli_ctx)
        )
        self.assertFalse(bad_wait["ok"])
        self.assertEqual(bad_wait["error"], "invalid_arguments")

    def test_notes_and_resolve_with_one_based_lines(self) -> None:
        ctx = FakePluginContext(surface="desktop", cwd=str(self.work_dir))

        active_json = json.loads(tools.imark_notes({"path": "PLAN.md", "format": "json"}, ctx=ctx))
        self.assertTrue(active_json["ok"])
        self.assertEqual(active_json["count"], 1)
        self.assertEqual(active_json["resolved_hidden"], 1)
        line_no = active_json["notes"][0]["line"]
        self.assertEqual(line_no, 5)

        all_md = json.loads(
            tools.imark_notes({"path": "PLAN.md", "include_resolved": True, "format": "markdown"}, ctx=ctx)
        )
        self.assertTrue(all_md["ok"])
        self.assertEqual(all_md["count"], 2)
        self.assertEqual(all_md["resolved_hidden"], 0)
        self.assertIn("Clarify the batch size.", all_md["markdown"])
        self.assertIn("Already handled.", all_md["markdown"])

        bad_include = json.loads(
            tools.imark_notes({"path": "PLAN.md", "include_resolved": "false"}, ctx=ctx)
        )
        self.assertFalse(bad_include["ok"])
        self.assertEqual(bad_include["error"], "invalid_arguments")

        res = json.loads(
            tools.imark_resolve({"path": "PLAN.md", "lines": [line_no], "date": "2026-11-26"}, ctx=ctx)
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["resolved_count"], 1)
        self.assertEqual(res["resolved_lines"], [line_no])

        after = json.loads(tools.imark_notes({"path": "PLAN.md", "format": "json"}, ctx=ctx))
        self.assertEqual(after["count"], 0)
        self.assertEqual(after["resolved_hidden"], 2)

    def test_slash_commands(self) -> None:
        ctx = FakePluginContext(surface="desktop", cwd=str(self.work_dir))
        imark_plugin.register(ctx)

        out_open = ctx.commands["imark"]["handler"]("PLAN.md")
        out_rev = ctx.commands["imark-review"]["handler"]("PLAN.md")
        out_notes = ctx.commands["imark-notes"]["handler"]("PLAN.md --json")

        self.assertIn("Opened", out_open)
        self.assertIn("Imark review", out_rev)
        parsed_notes = json.loads(out_notes)
        self.assertTrue(parsed_notes["ok"])
        self.assertEqual(parsed_notes["count"], 1)

    def test_post_tool_call_hook_broadcasts_only_valid_successful_md_writes(self) -> None:
        ctx = FakePluginContext(surface="desktop", cwd=str(self.work_dir), config={"auto_open_plans": False})
        imark_plugin.register(ctx)
        hook = ctx.hooks["post_tool_call"][0]

        hook(tool_name="write_file", args={"path": "PLAN.md"}, result=json.dumps({"verified": True}))
        hook(tool_name="patch", args={"path": "PLAN.md"}, result=json.dumps({"success": True}))
        hook(tool_name="write_file", args={"path": "PLAN.md"}, result=json.dumps({"error": "disk full"}))
        hook(tool_name="write_file", args={"path": "script.py"}, result=json.dumps({"verified": True}))
        hook(
            tool_name="write_file",
            args={"path": str(Path.home() / ".ssh" / "id_rsa")},
            result=json.dumps({"verified": True}),
        )
        hook(tool_name="read_file", args={"path": "PLAN.md"}, result=json.dumps({"content": "hi"}))

        self.assertEqual(len(self.events), 2)
        self.assertEqual(self.events[0], ("imark", "file.changed", {"path": str(self.doc.resolve()), "tool": "write_file"}))
        self.assertEqual(self.events[1], ("imark", "file.changed", {"path": str(self.doc.resolve()), "tool": "patch"}))

        self.events.clear()
        ctx_opt = FakePluginContext(surface="desktop", cwd=str(self.work_dir), config={"auto_open_plans": True})
        imark_plugin.register(ctx_opt)
        hook_opt = ctx_opt.hooks["post_tool_call"][0]
        hook_opt(tool_name="write_file", args={"path": "PLAN.md"}, result=json.dumps({"verified": True}))

        self.assertEqual([e[1] for e in self.events], ["file.changed", "file.opened"])
        self.assertTrue(self.events[1][2]["auto_opened"])

    def test_late_decision_recovery_inplace_and_content(self) -> None:
        cli_ctx = FakePluginContext(surface="cli", cwd=str(self.work_dir))
        fake_proc = mock.Mock(returncode=0, stderr="", stdout="")
        t = [0.0]

        def fake_clock() -> float:
            return t[0]

        def fake_sleep(dt: float) -> None:
            t[0] += dt

        with (
            mock.patch.object(tools.sys, "platform", "darwin"),
            mock.patch.object(tools, "_is_imark_app_installed", return_value=True),
            mock.patch("tools.subprocess.run", return_value=fake_proc) as mock_run,
        ):
            # (a) In-place file times out, decision arrives later, re-call recovers and acks it.
            r1 = json.loads(
                tools.imark_review(
                    {"paths": ["PLAN.md"], "timeout_s": 5},
                    ctx=cli_ctx,
                    _clock=fake_clock,
                    _sleep_fn=fake_sleep,
                    _poll_s=5.0,
                )
            )
            self.assertEqual(r1["status"], "pending")
            nonce1 = r1["nonce"]

            # Resuming while still pending keeps the same nonce and re-launches the app.
            t[0] = 0.0
            r1_still = json.loads(
                tools.imark_review(
                    {"paths": ["PLAN.md"], "timeout_s": 5},
                    ctx=cli_ctx,
                    _clock=fake_clock,
                    _sleep_fn=fake_sleep,
                    _poll_s=5.0,
                )
            )
            self.assertEqual(r1_still["status"], "pending")
            self.assertEqual(r1_still["nonce"], nonce1)
            self.assertEqual(mock_run.call_count, 2)

            # Launch failure on resume returns the error and does NOT withdraw the request.
            with mock.patch.object(tools, "_is_imark_app_installed", return_value=False):
                r1_fail = json.loads(
                    tools.imark_review({"paths": ["PLAN.md"], "timeout_s": 5}, ctx=cli_ctx)
                )
                self.assertFalse(r1_fail["ok"])
                self.assertEqual(r1_fail["error"], "app_not_found")
                self.assertTrue((self.pending_dir / f"{nonce1}.json").exists())

            # Reviewer writes decision file after timeout.
            (self.pending_dir / f"{nonce1}.decision.json").write_text(
                json.dumps({"decision": "request-changes", "at": "2026-11-26T12:10:00Z"}),
                encoding="utf-8",
            )
            r1_done = json.loads(tools.imark_review({"paths": ["PLAN.md"]}, ctx=cli_ctx))
            self.assertEqual(r1_done["status"], "changes_requested")
            self.assertEqual(r1_done["nonce"], nonce1)
            self.assertEqual(len(r1_done["notes"]), 1)
            self.assertIn("Clarify the batch size.", r1_done["feedback"])
            self.assertFalse((self.pending_dir / f"{nonce1}.decision.json").exists())
            self.assertFalse((self.pending_dir / f"{nonce1}.json").exists())

            # (b) Ephemeral content review times out, decision arrives, resumed via paths=[file].
            t[0] = 0.0
            r2 = json.loads(
                tools.imark_review(
                    {"content": "# Ephemeral\n\nBody paragraph.\n", "title": "Draft", "timeout_s": 5},
                    ctx=cli_ctx,
                    _clock=fake_clock,
                    _sleep_fn=fake_sleep,
                    _poll_s=5.0,
                )
            )
            self.assertEqual(r2["status"], "pending")
            self.assertTrue(r2["ephemeral"])
            eph_file = Path(r2["file"])
            self.assertTrue(eph_file.exists())
            nonce2 = r2["nonce"]
            self.assertIn(r2["file"], r2["message"])

            eph_text = eph_file.read_text(encoding="utf-8")
            eph_file.write_text(
                eph_text
                + '\n<!-- imark quote="Body paragraph." by="reviewer" at="2026-11-26T12:12:00Z"\n'
                + "Tighten this section.\n-->\n",
                encoding="utf-8",
            )
            (self.pending_dir / f"{nonce2}.decision.json").write_text(
                json.dumps({"decision": "request-changes", "at": "2026-11-26T12:12:05Z"}),
                encoding="utf-8",
            )

            r2_done = json.loads(tools.imark_review({"paths": [str(eph_file)]}, ctx=cli_ctx))
            self.assertEqual(r2_done["status"], "changes_requested")
            self.assertEqual(r2_done["nonce"], nonce2)
            self.assertTrue(r2_done["ephemeral"])
            self.assertEqual(len(r2_done["notes"]), 1)
            self.assertIn("Tighten this section.", r2_done["feedback"])
            self.assertFalse((self.pending_dir / f"{nonce2}.decision.json").exists())
            self.assertFalse((self.pending_dir / f"{nonce2}.json").exists())

    def test_auto_open_plans_blocked_on_cron_messaging_and_subagent(self) -> None:
        for label, ctx in (
            ("cron", FakePluginContext(surface="desktop", cron={"job_id": "c1"}, cwd=str(self.work_dir), config={"auto_open_plans": True})),
            ("telegram", FakePluginContext(surface="telegram", cwd=str(self.work_dir), config={"auto_open_plans": True})),
        ):
            self.events.clear()
            imark_plugin.register(ctx)
            hook = ctx.hooks["post_tool_call"][0]
            hook(tool_name="write_file", args={"path": "PLAN.md"}, result=json.dumps({"verified": True}))
            self.assertEqual([e[1] for e in self.events], ["file.changed"], label)

        self.events.clear()
        desktop_ctx = FakePluginContext(surface="desktop", cwd=str(self.work_dir), config={"auto_open_plans": True})
        imark_plugin.register(desktop_ctx)
        hook = desktop_ctx.hooks["post_tool_call"][0]
        self.subagent_parent[0] = types.SimpleNamespace(platform="subagent", _delegate_depth=1)
        try:
            hook(tool_name="write_file", args={"path": "PLAN.md"}, result=json.dumps({"verified": True}))
        finally:
            self.subagent_parent[0] = types.SimpleNamespace(platform="cli", _delegate_depth=0)
        self.assertEqual([e[1] for e in self.events], ["file.changed"])

    def test_v4a_patch_mode_and_status_kwarg(self) -> None:
        ctx = FakePluginContext(surface="desktop", cwd=str(self.work_dir), config={"auto_open_plans": False})
        imark_plugin.register(ctx)
        hook = ctx.hooks["post_tool_call"][0]

        v4a = (
            "*** Begin Patch\n"
            "*** Update File: PLAN.md\n"
            "@@\n"
            " # Plan\n"
            "*** Add File: script.py\n"
            "+print('hi')\n"
            "*** End Patch\n"
        )
        hook(
            tool_name="patch",
            args={"mode": "patch", "patch": v4a},
            result=json.dumps({"success": True}),
            status="ok",
        )
        self.assertEqual(
            self.events,
            [("imark", "file.changed", {"path": str(self.doc.resolve()), "tool": "patch"})],
        )

        self.events.clear()
        moved_dir = self.work_dir / "moved"
        moved_dir.mkdir(exist_ok=True)
        moved_doc = moved_dir / "NEW.md"
        moved_doc.write_text("# Moved\n", encoding="utf-8")
        v4a_move = (
            "*** Begin Patch\n"
            "*** Update File: PLAN.md\n"
            "*** Move to: moved/NEW.md\n"
            "@@\n"
            " # Moved\n"
            "*** End Patch\n"
        )
        hook(
            tool_name="patch",
            args={"mode": "patch", "patch": v4a_move},
            result=json.dumps({"success": True}),
            status="ok",
        )
        self.assertEqual(
            self.events,
            [("imark", "file.changed", {"path": str(moved_doc.resolve()), "tool": "patch"})],
        )

        self.events.clear()
        hook(
            tool_name="patch",
            args={"mode": "patch", "patch": v4a},
            result=json.dumps({"success": True}),
            status="error",
        )
        self.assertEqual(self.events, [])

    def test_desktop_resume_pending_rebroadcasts_review_opened(self) -> None:
        desktop_ctx = FakePluginContext(surface="desktop", cwd=str(self.work_dir))
        self.events.clear()
        r1 = json.loads(tools.imark_review({"paths": ["PLAN.md"]}, ctx=desktop_ctx))
        self.assertTrue(r1["ok"])
        self.assertEqual(r1["status"], "awaiting_reviewer")
        self.assertEqual(len(self.events), 1)
        self.assertEqual(self.events[0][1], "review.opened")

        r2 = json.loads(tools.imark_review({"paths": ["PLAN.md"]}, ctx=desktop_ctx))
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["status"], "awaiting_reviewer")
        self.assertEqual(r2["nonce"], r1["nonce"])
        self.assertEqual(len(self.events), 2)
        self.assertEqual(self.events[1][1], "review.opened")
        self.assertEqual(self.events[1][2]["nonce"], r1["nonce"])

    def test_multi_scope_load_does_not_shadow_core_and_preserves_safety_denied(self) -> None:
        import importlib.util

        txt_file = self.work_dir / "notes.txt"
        txt_file.write_text("plain text\n", encoding="utf-8")

        saved_core = {
            k: sys.modules.pop(k)
            for k in list(sys.modules)
            if k == "core" or k.startswith("core.")
        }
        loaded_names: list[str] = []
        try:
            if "hermes_plugins" not in sys.modules:
                hp = types.ModuleType("hermes_plugins")
                hp.__path__ = []  # type: ignore[attr-defined]
                sys.modules["hermes_plugins"] = hp
                loaded_names.append("hermes_plugins")

            loaded_tools = []
            for suffix in ("imark_scope_a", "imark_scope_b"):
                pkg_name = f"hermes_plugins.{suffix}"
                spec = importlib.util.spec_from_file_location(
                    pkg_name,
                    REPO_ROOT / "__init__.py",
                    submodule_search_locations=[str(REPO_ROOT)],
                )
                assert spec is not None and spec.loader is not None
                mod = importlib.util.module_from_spec(spec)
                sys.modules[pkg_name] = mod
                loaded_names.append(pkg_name)
                spec.loader.exec_module(mod)
                loaded_names.extend(
                    k for k in sys.modules if k.startswith(f"{pkg_name}.")
                )
                loaded_tools.append(sys.modules[f"{pkg_name}.tools"])

            self.assertFalse(
                any(k == "core" or k.startswith("core.") for k in sys.modules),
                f"Unexpected top-level core* in sys.modules: {[k for k in sys.modules if k == 'core' or k.startswith('core.')]}",
            )

            ctx = FakePluginContext(surface="desktop", cwd=str(self.work_dir))
            for mod_tools in loaded_tools:
                res = json.loads(
                    mod_tools.imark_resolve({"path": str(txt_file), "lines": [1]}, ctx=ctx)
                )
                self.assertFalse(res["ok"])
                self.assertEqual(res["error"], "safety_denied")
        finally:
            for name in loaded_names:
                sys.modules.pop(name, None)
            sys.modules.update(saved_core)

    def test_session_b_cannot_consume_or_acknowledge_session_a_decision(self) -> None:
        from core.handshake import current_profile_name, get_review_by_nonce, record_review_decision

        desktop_ctx = FakePluginContext(surface="desktop", cwd=str(self.work_dir))
        imark_plugin.register(desktop_ctx)

        res_a = json.loads(
            tools.imark_review(
                {"paths": ["PLAN.md"], "wait": False},
                ctx=desktop_ctx,
                conversation_id="sess-A",
            )
        )
        self.assertTrue(res_a["ok"])
        self.assertEqual(res_a["status"], "awaiting_reviewer")
        nonce_a = res_a["nonce"]

        record_review_decision(
            nonce=nonce_a,
            decision="request-changes",
            session_id="sess-A",
            profile=current_profile_name(),
        )

        # Session B calls imark_review on the same path -> must NOT get or ack A's decision
        res_b = json.loads(
            tools.imark_review(
                {"paths": ["PLAN.md"], "wait": False},
                ctx=desktop_ctx,
                conversation_id="sess-B",
            )
        )
        self.assertTrue(res_b["ok"])
        self.assertEqual(res_b["status"], "awaiting_reviewer")
        self.assertNotEqual(res_b["nonce"], nonce_a)

        found_a = get_review_by_nonce(nonce_a)
        assert found_a is not None
        self.assertEqual(found_a[2], "decided")

        # Session A can still consume its own decision
        res_a_done = json.loads(
            tools.imark_review(
                {"paths": ["PLAN.md"], "wait": False},
                ctx=desktop_ctx,
                conversation_id="sess-A",
            )
        )
        self.assertEqual(res_a_done["status"], "changes_requested")
        self.assertEqual(res_a_done["nonce"], nonce_a)
        found_a_after = get_review_by_nonce(nonce_a)
        assert found_a_after is not None
        self.assertEqual(found_a_after[2], "acknowledged")

    def test_delivery_mode_tool_while_blocking_and_flips_async_on_desktop_timeout(self) -> None:
        from core.handshake import get_review_by_nonce

        desktop_ctx = FakePluginContext(surface="desktop", cwd=str(self.work_dir))
        imark_plugin.register(desktop_ctx)

        t = [0.0]

        def fake_clock() -> float:
            return t[0]

        def fake_sleep(dt: float) -> None:
            t[0] += dt

        # Non-blocking desktop -> async
        res_async = json.loads(
            tools.imark_review(
                {"paths": ["PLAN.md"], "wait": False},
                ctx=desktop_ctx,
                conversation_id="sess-async",
            )
        )
        found_async = get_review_by_nonce(res_async["nonce"])
        assert found_async is not None
        self.assertEqual(found_async[0].delivery_mode, "async")

        # Blocking desktop timeout -> starts 'tool', flips to 'async' on timeout
        res_timeout = json.loads(
            tools.imark_review(
                {"paths": ["PLAN.md"], "wait": True, "timeout_s": 5},
                ctx=desktop_ctx,
                conversation_id="sess-wait",
                _clock=fake_clock,
                _sleep_fn=fake_sleep,
                _poll_s=5.0,
            )
        )
        self.assertEqual(res_timeout["status"], "pending")
        self.assertIn("end your turn", res_timeout["message"].lower())
        found_wait = get_review_by_nonce(res_timeout["nonce"])
        assert found_wait is not None
        self.assertEqual(found_wait[0].delivery_mode, "async")

        # CLI timeout -> remains 'tool' so Desktop never auto-submits it
        cli_ctx = FakePluginContext(surface="cli", cwd=str(self.work_dir))
        t[0] = 0.0
        with mock.patch.object(tools, "_launch_imark_app", return_value=(None, None)) as mock_launch:
            res_cli = json.loads(
                tools.imark_review(
                    {"paths": ["PLAN.md"], "timeout_s": 5},
                    ctx=cli_ctx,
                    conversation_id="sess-cli",
                    _clock=fake_clock,
                    _sleep_fn=fake_sleep,
                    _poll_s=5.0,
                )
            )
            mock_launch.assert_called_once()
        self.assertEqual(res_cli["status"], "pending")
        self.assertIn("imark_review again", res_cli["message"])
        found_cli = get_review_by_nonce(res_cli["nonce"])
        assert found_cli is not None
        self.assertEqual(found_cli[0].delivery_mode, "tool")


if __name__ == "__main__":
    unittest.main()
