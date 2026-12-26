"""Subcommand dispatch for the local-coding-agent CLI (part 2)."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from ..benchmark import run_benchmark, write_artifact
from ..doctor import diagnose_environment
from ..mcp_config import (
    integrate_mcp_config,
    resolve_mcp_backend,
    sanitize_mcp_display,
    verify_mcp_config,
)
from ..memory import ModelMemoryManager
from ..mode_router import build_mode_router, classify_fast, classify_mode
from ..ollama_adapter import (
    OllamaError,
    backend_error_payload,
    build_client,
)
from ..profiles import get_profile
from ..skill_config import integrate_skill_config
from ..smoke import run_smoke_test
from ..task import TaskEnvelope

_SOURCE_EXTS = {
    ".py", ".ts", ".tsx", ".js", ".jsx", ".go", ".rs", ".java", ".rb",
    ".php", ".c", ".cpp", ".h", ".hpp", ".cs", ".sh", ".kt", ".swift",
}
_SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build"}

_SESSIONS_DIR = Path(".local-run") / "sessions"

_CHAT_SYSTEM_PROMPT = "You are a concise local coding assistant."


def _detect_relevant_files(workspace: Path, prompt: str) -> list[str]:
    """Mirror desktop auto-detection: bounded scan for source files to allowlist.

    Returns relative POSIX paths (as accepted by TaskEnvelope) for source files
    whose basename appears in the prompt; falls back to the first few source
    files if none match. Never recurses into build/vendor/cache dirs.
    """
    source_files: list[Path] = []
    for p in workspace.rglob("*"):
        if not p.is_file():
            continue
        parts = p.relative_to(workspace).parts
        if any(part in _SKIP_DIRS or part.startswith(".") for part in parts):
            continue
        if p.suffix.lower() in _SOURCE_EXTS:
            source_files.append(p)
    source_files.sort()
    # ponytail: bounded scan, 200 files is plenty for an isolated-context allowlist.
    source_files = source_files[:200]

    matched = [
        str(p.relative_to(workspace).as_posix())
        for p in source_files
        if p.name in prompt or p.stem in prompt
    ]
    # ponytail: cap at max_files=5 so BoundedRepositoryTools never rejects a
    # prompt that names more files than the allowlist permits.
    if matched:
        return matched[:5]
    return [str(p.relative_to(workspace).as_posix()) for p in source_files[:5]]


def _detect_test_checks(workspace: Path) -> list[str]:
    if (workspace / "tests").is_dir():
        return ["pytest tests/"]
    if (workspace / "test").is_dir():
        return ["pytest test/"]
    for p in workspace.rglob("test_*.py"):
        if not p.is_file():
            continue
        if any(part in _SKIP_DIRS or part.startswith(".") for part in p.relative_to(workspace).parts):
            continue
        return [f"pytest {p.relative_to(workspace).as_posix()}"]
    return []


def _detect_files_or_raise(workspace: Path, prompt: str) -> list[str]:
    files = _detect_relevant_files(workspace, prompt)
    if files:
        return files
    raise ValueError(
        "no source files detected in workspace; specify a workspace containing source files"
    )


def _profile_for_args(args: argparse.Namespace):
    overrides: dict[str, object] = {}
    if getattr(args, "model", None):
        overrides["model"] = args.model
    num_ctx = getattr(args, "num_ctx", None)
    if num_ctx is not None:
        overrides["num_ctx"] = num_ctx
    return get_profile(args.profile, **overrides)


def _sanitize_session_id(session_id: str) -> str:
    safe = "".join(c if c.isalnum() or c in "._-" else "_" for c in session_id)[:80]
    return safe or "session"


def _load_session_log(session_id: str):
    from ..session_events import SessionLog

    log_path = _SESSIONS_DIR / f"{_sanitize_session_id(session_id)}.jsonl"
    if log_path.exists():
        return SessionLog.load_from_jsonl(log_path), True
    _SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    return SessionLog(session_id=_sanitize_session_id(session_id), storage_dir=_SESSIONS_DIR), False


def _run_chat_repl(args: argparse.Namespace) -> int:
    from datetime import datetime

    from ..session_events import derive_messages

    session_id = getattr(args, "session_id", None) or (
        "chat-" + datetime.now().strftime("%Y%m%d-%H%M%S")
    )
    try:
        log, resumed = _load_session_log(session_id)
    except Exception as error:
        print(f"Error: cannot load session {session_id!r}: {error}", file=sys.stderr)
        return 1
    if resumed:
        print(f"[RESUMED session {log.session_id} — {len(log)} events]")
    else:
        log.record_created(metadata={"profile": args.profile, "workspace": str(args.workspace)})
        print(f"[NEW session {log.session_id}] Multi-turn chat REPL. Type 'exit' or Ctrl+C to stop.")

    try:
        profile = _profile_for_args(args)
        client = build_client(profile)
    except OllamaError as error:
        print(json.dumps(backend_error_payload(error), ensure_ascii=False, indent=2))
        return 2

    from ..chat_compaction import fit_history

    interrupted = False
    sticky_boundary = 0
    while True:
        try:
            line = input("you> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not line:
            continue
        if line.lower() in {"exit", "quit", "/exit", "/quit"}:
            break
        log.record_user_prompt(line)
        messages = [{"role": "system", "content": _CHAT_SYSTEM_PROMPT}, *derive_messages(log.events)]
        messages, cinfo = fit_history(
            messages, max(1024, profile.num_ctx - 1024), sticky_boundary
        )
        sticky_boundary = cinfo["next_sticky_boundary"]
        try:
            resp = client.chat(messages)
        except KeyboardInterrupt:
            print("\n[interrupted]")
            interrupted = True
            break
        except OllamaError as error:
            print(json.dumps(backend_error_payload(error), ensure_ascii=False, indent=2))
            return 2
        reply = (resp.get("message") or {}).get("content") or ""
        if cinfo["compacted"]:
            print("[context compacted]")
        log.record_model_turn(content=reply, model=profile_model_name(args))
        print(f"assistant> {reply}")

    log.record_completed(
        "interrupted" if interrupted else "success",
        summary="repl closed by user",
    )
    print(f"[Session saved: {log.log_path}]")
    return 0


def profile_model_name(args: argparse.Namespace) -> str:
    overrides = {"model": args.model} if getattr(args, "model", None) else {}
    return get_profile(args.profile, **overrides).model


def _handle_chat(args: argparse.Namespace) -> int:
    if getattr(args, "list_sessions", False):
        return _handle_sessions_list(getattr(args, "json", False), getattr(args, "limit", 50) or 50)

    if getattr(args, "repl", False):
        return _run_chat_repl(args)

    if not args.prompt or not args.prompt.strip():
        if getattr(args, "json", False):
            print(json.dumps({"status": "failed", "message": "prompt is required"}, ensure_ascii=False, indent=2))
        else:
            print("Error: prompt is required", file=sys.stderr)
        return 1

    if args.mode == "hybrid":
        try:
            # ponytail: router uses the small default profile, not the main one.
            router = build_mode_router()
            mode = classify_mode(
                args.prompt,
                router=router,
                counter=0,
                recent_prompts=[args.prompt],
            )
        except Exception:
            mode = classify_mode(args.prompt, router=None)
    else:
        mode = args.mode
        # A question never needs a patch: route it to chat even when the user
        # explicitly picked build (mirrors the desktop handler's classifier gate).
        if mode != "plan" and classify_fast(args.prompt) == "chat":
            mode = "chat"

    try:
        from ..controller import Controller

        if mode == "plan":
            # Read-only Controller path mirrors desktop: real allowlisted files,
            # mutation tools blocked, output shaped like PlanArtifact.to_dict().
            profile = _profile_for_args(args)
            client = build_client(profile)
            workspace = Path(args.workspace)
            files = _detect_files_or_raise(workspace, args.prompt)
            checks = _detect_test_checks(workspace)
            task = TaskEnvelope(
                id="chat-plan",
                goal=args.prompt,
                files=tuple(files),
                checks=tuple(checks),
            )
            run = Controller(
                client,
                args.workspace,
                blocked_tools={"propose_patch", "run_tests"},
            ).run(task)
            summary = run.get("summary") or ""
            risks = run.get("risks") or []
            files_to_modify = list(files)
            plan = {
                "goal": args.prompt,
                "steps": [summary] if summary else [],
                "risks": [
                    str(r.get("message", "")) if isinstance(r, dict) else str(r)
                    for r in risks
                ],
                "files_to_modify": [str(f) for f in files_to_modify],
            }
            result = {
                "status": "completed" if run.get("status") == "accepted" else "failed",
                "mode": mode,
                "message": summary or f"Plan generated for '{args.prompt}'.",
                "patch": "",
                "plan": plan,
                "checks": run.get("checks") or [],
            }
        elif mode == "chat":
            client = build_client(_profile_for_args(args))
            resp = client.chat([
                {"role": "system", "content": _CHAT_SYSTEM_PROMPT},
                {"role": "user", "content": args.prompt},
            ])
            reply = (resp.get("message") or {}).get("content") or ""
            result = {
                "status": "completed",
                "mode": mode,
                "message": reply,
                "patch": "",
                "plan": None,
                "checks": [],
            }
        else:  # build
            profile = _profile_for_args(args)
            client = build_client(profile)
            workspace = Path(args.workspace)
            files = _detect_files_or_raise(workspace, args.prompt)
            checks = _detect_test_checks(workspace)
            task = TaskEnvelope(
                id="chat-build",
                goal=args.prompt,
                files=tuple(files),
                checks=tuple(checks),
            )
            run = Controller(client, args.workspace).run(task)
            result = {
                "status": "completed" if run.get("status") == "accepted" else "failed",
                "mode": mode,
                "message": run.get("summary") or "",
                "patch": run.get("patch") or "",
                "plan": None,
                "checks": run.get("checks") or [],
            }
    except OllamaError as error:
        payload = backend_error_payload(error)
        if getattr(args, "json", False):
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"Error: {error}", file=sys.stderr)
            hint = (payload.get("error") or {}).get("hint")
            if hint:
                print(f"Hint: {hint}", file=sys.stderr)
        return 2
    except Exception as error:
        if getattr(args, "json", False):
            print(json.dumps({"status": "failed", "mode": mode, "message": str(error), "patch": "", "plan": None, "checks": []}, ensure_ascii=False, indent=2))
        else:
            print(f"Error: {error}", file=sys.stderr)
        return 1

    if getattr(args, "json", False):
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"[{mode.upper()}]")
        print(result.get("message") or "(no response)")
        if result.get("plan"):
            print(json.dumps(result["plan"], ensure_ascii=False, indent=2))
    return 0 if result["status"] == "completed" else 1


def _iter_session_logs():
    from ..session_events import SessionLog

    if not _SESSIONS_DIR.is_dir():
        return
    for path in sorted(_SESSIONS_DIR.glob("*.jsonl")):
        try:
            yield SessionLog.load_from_jsonl(path)
        except Exception:
            continue  # ponytail: skip corrupt/partial session files.


def _index_sessions(engine) -> None:
    for log in _iter_session_logs():
        try:
            record = engine.get_session_record(log.session_id)
            if record is None or record["event_count"] != len(log):
                engine.index_session_log(log)
        except Exception:
            continue


def _handle_sessions_list(as_json: bool, limit: int = 50) -> int:
    from ..session_query import get_default_engine

    engine = get_default_engine(_SESSIONS_DIR / "index.db")
    _index_sessions(engine)
    sessions = engine.list_sessions(limit=limit)
    if as_json:
        print(json.dumps({"sessions": sessions}, ensure_ascii=False, indent=2))
        return 0
    if not sessions:
        print("No persisted sessions found. Start one with: local-agent chat --repl")
        return 0
    print(f"{'SESSION ID':<32} {'EVENTS':<8} {'UPDATED':<25} STATUS")
    print("-" * 84)
    for s in sessions:
        print(f"{s['session_id']:<32} {s['event_count']:<8} {str(s['updated_at']):<25} {s['status'] or '-'}")
    return 0


def _handle_sessions(args: argparse.Namespace) -> int:
    from ..session_query import get_default_engine

    action = getattr(args, "session_action", "list") or "list"
    if action == "show":
        if not args.session_id:
            print(json.dumps({"status": "failed", "error": "session id required for 'show'"}, ensure_ascii=False))
            return 2
        engine = get_default_engine(_SESSIONS_DIR / "index.db")
        _index_sessions(engine)
        stored_id = _sanitize_session_id(args.session_id)
        trace = engine.get_session_trace(stored_id)
        record = engine.get_session_record(stored_id)
        if not trace and record is None:
            print(json.dumps({"status": "failed", "error": f"unknown session: {args.session_id!r}"}, ensure_ascii=False))
            return 1
        payload = {"record": record, "events": trace}
        if getattr(args, "json", False):
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"Session {stored_id} — {len(trace)} events")
            for ev in trace:
                kind = ev.get("event_type")
                ts = str(ev.get("timestamp", ""))[:19]
                if kind == "user_prompt":
                    print(f"[{ts}] you> {ev.get('content', '')}")
                elif kind == "model_turn":
                    print(f"[{ts}] assistant> {ev.get('content', '')}")
                elif kind == "session_completed":
                    print(f"[{ts}] (completed: {ev.get('status')})")
                elif kind == "session_created":
                    print(f"[{ts}] (session started)")
                else:
                    print(f"[{ts}] ({kind})")
        return 0

    return _handle_sessions_list(getattr(args, "json", False), getattr(args, "limit", 50) or 50)


def _handle_skill(args: argparse.Namespace) -> int:
    dry_run = not args.write or args.dry_run
    res = integrate_skill_config(
        client=args.client,
        workspace=args.workspace,
        target_path=args.path,
        dry_run=dry_run,
        print_content=args.print_content,
    )
    if args.print_content:
        content = res.get("content", "")
        try:
            print(content)
        except UnicodeEncodeError:
            if hasattr(sys.stdout, "buffer"):
                sys.stdout.buffer.write(content.encode("utf-8", errors="replace"))
                sys.stdout.buffer.write(b"\n")
                sys.stdout.buffer.flush()
            else:
                print(content.encode("ascii", errors="replace").decode("ascii"))
        return 0

    if args.json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
    else:
        if "results" in res:
            print(f"--- Multi-Agent Skill Installation ({'Preview' if dry_run else 'Installed'}) ---")
            for sub_res in res["results"]:
                status = "[DRY-RUN]" if dry_run else "[OK]"
                print(f"{status} {sub_res['client'].upper()}: {sub_res['path']}")
            if dry_run:
                print("\nUse --write to write SKILL.md into these directories.")
        else:
            status = "[DRY-RUN]" if dry_run else "[OK]"
            print(f"{status} {res.get('client', 'custom').upper()}: {res.get('path')}")
            if dry_run:
                print("\nUse --write to write SKILL.md into this path.")
    return 0


def _handle_doctor(args: argparse.Namespace) -> int:
    if getattr(args, "fix", False):
        from ..doctor import remediate_environment

        write = not getattr(args, "dry_run", False)
        fix_rep = remediate_environment(
            endpoint=getattr(args, "endpoint", None) or "http://127.0.0.1:11434",
            write=write,
        )
        if args.json:
            print(json.dumps(fix_rep.to_dict(), indent=2, ensure_ascii=False))
        else:
            print(fix_rep.render_text())
        return 0 if fix_rep.success else 1

    try:
        report = diagnose_environment(
            endpoint=getattr(args, "endpoint", None),
            profile=getattr(args, "profile", None),
            probe_tools=getattr(args, "probe_tools", False),
        )
    except ValueError as error:
        if args.json:
            print(json.dumps({"status": "failed", "error": {"kind": "input", "message": str(error)}}, ensure_ascii=False, indent=2))
        else:
            print(f"[ERROR] {error}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(report.to_dict(), indent=2, ensure_ascii=False))
    else:
        print(report.render_text())
    if getattr(args, "strict", False):
        return 0 if report.healthy else 1
    return 0


def _render_mcp_verify_item(item: dict) -> list[str]:
    status = "OK" if item.get("ok") else "FAILED"
    lines = [f"[{status}] MCP verification: {item.get('client')} ({item.get('path', 'n/a')})"]
    lines.append(f"  Verifier Python: {item.get('verifier_python')} ({item.get('verifier_python_version')})")
    lines.append(f"  Verifier SDK: mcp {item.get('verifier_sdk')}")
    lines.append(f"  cwd: {item.get('cwd')}")
    if item.get("command"):
        rendered_args = " ".join(str(arg) for arg in (item.get("args") or []))
        lines.append(f"  command: {item.get('command')} {rendered_args}".rstrip())
    for stage in item.get("stages") or []:
        tag = {"ok": "OK", "failed": "FAIL", "warning": "WARN", "skipped": "SKIP"}.get(
            stage.get("status"), str(stage.get("status")).upper()
        )
        lines.append(f"  [{tag}] {stage.get('stage')}: {stage.get('detail', '')}")
    if item.get("tools") is not None:
        lines.append(f"  tools: {', '.join(item.get('tools') or []) or '(none)'}")
    backend = item.get("backend")
    if isinstance(backend, dict):
        if backend.get("status") == "ok":
            lines.append(
                f"  backend: {backend.get('provider')} {backend.get('endpoint')} "
                f"alias={backend.get('model')} ({backend.get('served_count')} models)"
            )
        elif backend.get("status") == "skipped":
            lines.append(f"  backend: skipped ({backend.get('reason')})")
    for warning in item.get("warnings") or []:
        lines.append(f"  warning: {warning}")
    if not item.get("ok"):
        lines.append(f"  failure stage: {item.get('stage')}")
        lines.append(f"  error kind: {item.get('error_kind')}")
        lines.append(f"  reason: {item.get('error')}")
        if item.get("hint"):
            lines.append(f"  hint: {item.get('hint')}")
    return lines


def _render_mcp_verify_report(report: dict) -> str:
    if "results" in report:
        lines: list[str] = []
        results = report.get("results") or []
        if not results:
            lines.append("[FAILED] MCP verification: no MCP clients detected")
            return "\n".join(lines)
        for index, item in enumerate(results):
            if index:
                lines.append("")
            lines.extend(_render_mcp_verify_item(item))
        return "\n".join(lines)
    return "\n".join(_render_mcp_verify_item(report))


def _handle_init_mcp(args: argparse.Namespace) -> int:
    try:
        selection = resolve_mcp_backend(
            profile=args.profile,
            provider=getattr(args, "provider", None),
            model_alias=getattr(args, "model_alias", None),
            endpoint=getattr(args, "endpoint", None),
            gguf=getattr(args, "gguf", None),
        )
    except ValueError as error:
        message = sanitize_mcp_display(str(error))
        if getattr(args, "json", False):
            print(json.dumps({"status": "failed", "error": {"kind": "input", "message": message}}, ensure_ascii=False, indent=2))
        else:
            print(f"[ERROR] {message}", file=sys.stderr)
        return 1

    def _verify() -> int:
        report = verify_mcp_config(
            client=args.client,
            workspace=args.workspace,
            target_path=args.path,
        )
        display = sanitize_mcp_display(report)
        if getattr(args, "json", False):
            print(json.dumps(display, ensure_ascii=False, indent=2))
        else:
            print(_render_mcp_verify_report(display))
        return 0 if report.get("ok") else 1

    if getattr(args, "verify", False) and not args.write:
        return _verify()

    emit_provider = selection["provider"] if selection["provider_explicit"] else None
    emit_alias = selection["model_alias"] if selection["alias_explicit"] else None
    emit_endpoint = selection["endpoint"] if selection["endpoint_explicit"] else None
    dry_run = not args.write or args.dry_run
    res = integrate_mcp_config(
        client=args.client,
        workspace=args.workspace,
        profile=args.profile,
        target_path=args.path,
        dry_run=dry_run,
        endpoint=emit_endpoint,
        provider=emit_provider,
        model_alias=emit_alias,
    )
    failed = False
    display = sanitize_mcp_display(res)
    if "results" in res:
        if not getattr(args, "json", False):
            print(f"--- Multi-Client MCP Configuration ({'Preview' if dry_run else 'Write'}) ---")
            for sub_res in display["results"]:
                if sub_res.get("status") == "failed":
                    print(f"[ERROR] {sub_res['client']}: {sub_res['error']}", file=sys.stderr)
                    failed = True
                    continue
                status = "[DRY-RUN]" if dry_run else "[OK]"
                print(f"{status} {sub_res['client'].upper()}: {sub_res['path']}")
            if dry_run and not failed:
                print("\nUse --write to automatically merge these configs into the files.")
        else:
            failed = any(sub_res.get("status") == "failed" for sub_res in res["results"])
    else:
        if res.get("status") == "failed":
            failed = True
            if not getattr(args, "json", False):
                print(f"[ERROR] {display['error']}", file=sys.stderr)
        elif not getattr(args, "json", False):
            if dry_run:
                print(f"--- MCP Configuration Preview ({args.client}) ---")
                print(f"Target Path: {display['path']}")
                config = display["config"]
                print(config if isinstance(config, str) else json.dumps(config, indent=2, ensure_ascii=False))
                print("\nUse --write to automatically merge this config into the file.")
            else:
                print(f"[OK] Successfully integrated MCP server into: {res['path']}")
    if getattr(args, "json", False) and (failed or not getattr(args, "verify", False)):
        print(json.dumps(display, ensure_ascii=False, indent=2))
    if failed:
        return 1
    if getattr(args, "verify", False):
        return _verify()
    return 0


def _handle_smoke(args: argparse.Namespace) -> int:
    res = run_smoke_test(
        profile_name=args.profile,
        use_mock=args.mock,
        fallback_to_mock=getattr(args, "allow_mock_fallback", False),
        verbose=True,
    )
    return 0 if res["success"] and (res.get("backend_verified") or res.get("synthetic")) else 1


def _handle_serve_mcp(args: argparse.Namespace) -> int:
    from dataclasses import replace

    from ..mcp_server import build_server
    from ..service import DelegationService, default_idempotency_dir

    provider = getattr(args, "provider", None)
    model_alias = getattr(args, "model_alias", None)
    try:
        selection = resolve_mcp_backend(
            args.profile,
            provider=provider,
            model_alias=model_alias,
            endpoint=args.endpoint,
        )
    except ValueError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 2
    effective_endpoint = selection["endpoint"] if (args.endpoint or provider) else None
    overrides: dict[str, object] = {}
    if provider:
        overrides["provider"] = selection["provider"]
    if model_alias:
        overrides["model"] = selection["model_alias"]

    def model_factory(profile):
        if not overrides:
            return build_client(profile)
        return build_client(replace(profile, **overrides))

    ws_path = str(Path(args.workspace).resolve())
    service = DelegationService(
        {args.workspace_ref: ws_path},
        model_factory=model_factory,
        default_profile=args.profile,
        endpoint=effective_endpoint,
        idempotency_dir=default_idempotency_dir(),
    )
    server = build_server(service, enable_tasks=args.enable_tasks)
    server.run(transport="stdio")
    return 0


def _handle_serve_acp(args: argparse.Namespace) -> int:
    from ..acp_server import AcpServer

    server = AcpServer(
        default_workspace=args.workspace,
        default_profile=args.profile,
        framing=args.framing,
    )
    server.serve()
    return 0


def _handle_monitor(args: argparse.Namespace) -> int:
    from ..monitor import MonitorServer
    from ..stats import DelegationStats, default_stats_path

    if args.subcommand in ("ui", "app"):
        print("=" * 72)
        print(" [EXPERIMENTAL PREVIEW] Web Workbench UI is experimental incubation.")
        print(" Full standalone Desktop Harness redesign is currently in progress.")
        print("=" * 72)

    stats = DelegationStats()
    server = MonitorServer(host=args.host, port=args.port, stats=stats, stats_path=default_stats_path())
    path_name = "workbench" if args.subcommand in ("ui", "app") else "dashboard"
    print(f"Starting server on {server.url}/{path_name} (Press Ctrl+C to stop)...")
    server.start()
    try:
        while True:
            import time

            time.sleep(1)
    except KeyboardInterrupt:
        server.stop()
        print("\nServer stopped.")
    return 0


def _handle_desktop(args: argparse.Namespace) -> int:
    from ..desktop import launch_desktop_app

    return launch_desktop_app(
        host=args.host,
        port=args.port,
        workspace=args.workspace,
        default_profile=args.profile,
        browser=getattr(args, "browser", False),
        headless=getattr(args, "headless", False),
        exit_on_stdin_close=getattr(args, "exit_on_stdin_close", False),
    )


def _handle_scan_models(args: argparse.Namespace) -> int:
    from ..model_scanner import get_model_registry

    registry = get_model_registry()
    if getattr(args, "add_dir", None):
        added = registry.add_custom_directory(args.add_dir)
        res = {"status": "added" if added else "already_present", "directory": args.add_dir}
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0
    if getattr(args, "remove_dir", None):
        removed = registry.remove_custom_directory(args.remove_dir)
        res = {"status": "removed" if removed else "not_found", "directory": args.remove_dir}
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0
    if getattr(args, "list_dirs", False):
        dirs = registry.list_custom_directories()
        res = {"custom_directories": dirs}
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    target_drives = [d.strip() for d in args.drives.split(",") if d.strip()] if getattr(args, "drives", None) else None
    discovered = registry.scan(deep=getattr(args, "deep", False), target_drives=target_drives)
    models_data = [m.to_dict() for m in discovered]
    if getattr(args, "json", False):
        print(json.dumps({"total_models": len(models_data), "models": models_data}, indent=2, ensure_ascii=False))
    else:
        print(f"--- Discovered Local GGUF Models ({len(models_data)}) ---")
        for m in models_data:
            print(f"[{m['backend'].upper()}] {m['name']} ({m['size_gb']} GB) -> {m['path']}")
    return 0


def _handle_benchmark(args: argparse.Namespace) -> int:
    from dataclasses import replace
    if (not 0 <= getattr(args, 'repair_rounds', 0) <= 5 or
            not 1 <= getattr(args, 'samples', 1) <= 5 or
            not 1 <= getattr(args, 'max_model_calls', 30) <= 100 or args.benchmark_repeats <= 0):
        print(json.dumps({'status': 'failed', 'error': {'kind': 'input', 'message': 'benchmark quality limits out of range'}}))
        return 1
    overrides = {}
    if args.endpoint:
        overrides["endpoint"] = args.endpoint
    if getattr(args, 'model_tag', None):
        overrides['model'] = args.model_tag
    for name in ('num_ctx', 'num_predict', 'think'):
        if getattr(args, name, None) is not None:
            overrides[name] = getattr(args, name)
    names = tuple(args.benchmark_models or (
        "qwen3-8b-q6k",
        "qwen3.8-27b-q4",
        "qwen2.5-coder",
        "ornith-9b",
        "qwen3-coder-30b",
        "devstral-small-2-24b",
    ))
    artifact = {
        "schema": "local-coding-agent/benchmark-v1",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "repeats": args.benchmark_repeats,
        "models": [],
    }
    for name in names:
        benchmark_profile = get_profile(
            name,
            **overrides,
            timeout_seconds=args.benchmark_timeout_seconds,
        )
        benchmark_client = build_client(benchmark_profile)
        try:
            available = benchmark_client.available_models()
            available_names = {
                item.get("name")
                for item in available.get("models", [])
                if isinstance(item, dict) and isinstance(item.get("name"), str)
            }
            if benchmark_profile.model not in available_names:
                artifact["models"].append(
                    {
                        "profile": name,
                        "model": benchmark_profile.model,
                        "status": "unavailable",
                        "error": f"model is not present in Ollama /api/tags: {benchmark_profile.model}",
                    }
                )
                continue
            model_info = next(
                (
                    item
                    for item in available.get("models", [])
                    if isinstance(item, dict) and item.get("name") == benchmark_profile.model
                ),
                {},
            )
            memory = ModelMemoryManager(benchmark_client)
            memory_before = memory.snapshot().as_dict()
            if memory_before["models"]:
                memory.unload_all()
            if getattr(args, "ladder", False):
                from ..capability import CapabilityLadder
                ladder = CapabilityLadder()
                ladder_vec = ladder.evaluate(name, benchmark_client, max_turns=args.max_turns)
                run = {
                    "profile": benchmark_profile.__dict__,
                    "status": "completed",
                    "capability_ladder": ladder_vec.as_dict(),
                }
            else:
                run = run_benchmark(
                    name,
                    benchmark_client,
                    repeats=args.benchmark_repeats,
                    max_turns=args.max_turns,
                    suite=getattr(args, 'suite', 'default'),
                    max_repair_rounds=getattr(args, 'repair_rounds', 0),
                    samples=getattr(args, 'samples', 1),
                    strategy=getattr(args, 'strategy', 'single'),
                    max_model_calls=getattr(args, 'max_model_calls', 30),
                    model_factory=lambda index: build_client(benchmark_profile if index == 0 else replace(
                        benchmark_profile, temperature=(0.2, 0.5, 0.8)[(index - 1) % 3],
                        seed=(benchmark_profile.seed or 0) + index)),
                )

            run["profile"] = benchmark_profile.__dict__
            run["status"] = "completed"
            run["memory_before"] = memory_before
            run["memory_after"] = memory.snapshot().as_dict()
            run["ollama_model_info"] = {
                key: model_info.get(key)
                for key in ("name", "size", "digest", "details", "capabilities")
                if key in model_info
            }
            artifact["models"].append(run)
        except OllamaError as error:
            artifact["models"].append(
                {
                    "profile": name,
                    "model": benchmark_profile.model,
                    "status": "unavailable",
                    "error": {"kind": error.kind, "message": str(error)},
                }
            )
    write_artifact(args.benchmark_output, artifact)
    if getattr(args, "ladder", False) and not getattr(args, "json", False):
        for m in artifact["models"]:
            if m.get("status") == "completed" and "capability_ladder" in m:
                lad = m["capability_ladder"]
                print("\n" + "=" * 64)
                print(f"  Capability Ladder — {lad['model']}")
                print(f"  Overall Tier {lad['overall_tier']}: {lad['tier_label']}")
                print("=" * 64)
                print(f"  Granularity: {lad['granularity_tolerance']} | Gen Speed: {lad['tps_generation']} tok/s")
                print(f"  Confidence CI95: {lad['confidence_95_ci']} | Correctness: {lad['correctness_percent']}%")
                print("-" * 64)
                for t_idx, t_data in sorted(lad.get("tested_tiers", {}).items()):
                    mark = "[PASS]" if t_data.get("status") == "passed" else "[FAIL]"
                    print(f"  Tier {t_idx} ({t_data.get('label')}): {mark} {t_data.get('passed_cases')}/{t_data.get('total_cases')} ({t_data.get('score_percent')}%)")
                print("=" * 64 + "\n")
    else:
        print(json.dumps(artifact, ensure_ascii=True, indent=2))
    return 0 if artifact["models"] and all(item["status"] == "completed" for item in artifact["models"]) else 1
