"""Subcommand dispatch for the local-coding-agent CLI (part 1)."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

from ..atomizer import TaskBudget, decompose, preflight
from ..calibration import calibrate_for_model
from ..controller import Controller, mediated_apply
from ..delegator import BY_FILES, PER_FILE
from ..memory import ModelMemoryManager
from ..ollama_adapter import OllamaError, backend_error_payload, build_client, diagnostic_hint
from ..profiles import get_profile, list_profiles
from ..redaction import redact_result
from ..stats import append_stats, default_stats_path
from ..task import TaskEnvelope
from ..quality import run_quality
from ..controller._scratch import verify_in_scratch

from ._input import load_task_input


def _apply_cli_test_policy(task: TaskEnvelope, args: argparse.Namespace) -> TaskEnvelope:
    """Merge CLI --allow-test-edits/--test-file overrides into a loaded task."""
    from dataclasses import replace

    updates: dict[str, Any] = {}
    allow_test_edits = getattr(args, "allow_test_edits", None)
    if allow_test_edits is True:
        updates["allow_test_edits"] = True
    extra_test_files = tuple(getattr(args, "test_files", None) or ())
    if extra_test_files:
        updates["test_files"] = tuple(dict.fromkeys((*task.test_files, *extra_test_files)))
    if not updates:
        return task
    return replace(task, **updates)


def _normalize_cli_result(result: dict[str, Any]) -> dict[str, Any]:
    """Preserve controller fields, redact output and fill stable defaults."""
    redacted_result, redacted = redact_result(dict(result))
    if redacted:
        redacted_result["redacted_secrets"] = int(redacted_result.get("redacted_secrets", 0)) + redacted
    redacted_result.setdefault("test_edits", False)
    redacted_result.setdefault("test_files", [])
    redacted_result.setdefault("redacted_secrets", 0)
    return redacted_result


def _annotate_backend_error(result: dict) -> None:
    error = result.get("error")
    if isinstance(error, dict):
        hint = diagnostic_hint(error.get("kind"))
        if hint:
            error["hint"] = hint


def _persist_proposal(result: dict, task_id: str) -> None:
    """Write an accepted/candidate patch to disk so it survives the process."""
    patch = result.get("patch")
    if not isinstance(patch, str) or not patch.strip():
        return
    safe_id = "".join(c if c.isalnum() or c in "._-" else "_" for c in (task_id or "proposal"))[:80]
    try:
        proposals_dir = Path(".local-run") / "proposals"
        proposals_dir.mkdir(parents=True, exist_ok=True)
        proposal_path = proposals_dir / f"{safe_id}.patch"
        proposal_path.write_text(patch, encoding="utf-8")
        result["patch_file"] = str(proposal_path)
    except OSError:
        pass  # ponytail: persistence is best-effort; never fail a finished run.


def _handle_delegate(args: argparse.Namespace) -> int:
    started_ns = time.monotonic_ns()
    try:
        task = load_task_input(args.task, getattr(args, "task_file", None))
        task = _apply_cli_test_policy(task, args)
        if getattr(args, 'num_predict', None) is not None and args.num_predict <= 0:
            raise ValueError('num-predict must be positive')
        repair_rounds = getattr(args, 'repair_rounds', 2)
        recover_edits_json = getattr(args, 'recover_edits_json', False)
        recover_check_quotes = getattr(args, 'recover_check_quotes', False)
        direct_edits = getattr(args, 'direct_edits', False)
        if direct_edits and len(task.files) != 1:
            raise ValueError('--direct-edits requires exactly one task file')
        samples = getattr(args, 'samples', 1)
        strategy = getattr(args, 'strategy', 'single')
        for enabled, flag in ((direct_edits, '--direct-edits'),
                              (recover_edits_json, '--recover-edits-json'),
                              (recover_check_quotes, '--recover-check-quotes')):
            if enabled and (not task.checks or repair_rounds <= 0 or strategy != 'single'):
                raise ValueError(f'{flag} requires task checks, positive --repair-rounds and --strategy single')
        max_model_calls = getattr(args, 'max_model_calls', 30)
        if not 0 <= repair_rounds <= 5 or not 1 <= samples <= 5 or not 1 <= max_model_calls <= 100:
            raise ValueError('quality limits out of range: repairs 0..5, samples 1..5, model calls 1..100')
        drafts = getattr(args, 'speculative_drafts', 1)
        if not 1 <= drafts <= min(5, max_model_calls):
            raise ValueError('speculative drafts must be 1..5 and fit max-model-calls')
        if drafts > 1 and (samples > 1 or strategy != 'single'):
            raise ValueError('speculative drafts require samples=1 and strategy=single')
        if getattr(args, "speculative_drafts", 1) > 1:
            if args.apply:
                # Each racer runs against the same checkout. Applying here
                # would let losing drafts mutate files before a winner is
                # selected; speculative mode is proposal-only until a single
                # result is chosen and explicitly mediated elsewhere.
                print(
                    json.dumps(
                        {
                            "status": "rejected",
                            "error": {
                                "kind": "speculative_apply_unsupported",
                                "message": "--apply cannot be combined with --speculative-drafts; speculative drafts are proposal-only",
                            },
                            "applied": False,
                        },
                        ensure_ascii=True,
                        indent=2,
                    )
                )
                return 1
            from threading import Event
            from ..speculative_racing import SpeculativeRacer

            def _make_runner(draft_idx: int):
                def _run(cancel_ev: Event) -> dict[str, Any]:
                    overrides: dict[str, Any] = {}
                    if args.endpoint:
                        overrides["endpoint"] = args.endpoint
                    if args.num_ctx is not None:
                        overrides["num_ctx"] = args.num_ctx
                    if getattr(args, "model", None):
                        overrides["model"] = args.model
                    temp = 0.0 if draft_idx == 0 else min(0.15 * draft_idx, 0.7)
                    overrides["temperature"] = temp
                    for name in ('think', 'num_predict'):
                        if getattr(args, name, None) is not None:
                            overrides[name] = getattr(args, name)
                    prof = get_profile(args.profile, **overrides)
                    cl = build_client(prof)
                    result = run_quality(task, lambda _: Controller(
                        cl, args.workspace, max_turns=args.max_turns, cancel_event=cancel_ev,
                        max_repair_rounds=repair_rounds, recover_edits_json=recover_edits_json,
                        recover_check_quotes=recover_check_quotes, direct_edits=direct_edits),
                        max_model_calls=max_model_calls // drafts,
                        cancel_event=cancel_ev)
                    if result.get('status') == 'accepted' and task.checks and result.get('verification', {}).get('mode') != 'scratch':
                        verdict = verify_in_scratch(args.workspace, result.get('patch') or '', task,
                                                    cancel_event=cancel_ev, audit=result.setdefault('audit', []))
                        result['checks'] = verdict.checks
                        result['verification'] = {'mode': 'scratch' if verdict.state in ('passed', 'failed') else 'none', 'rounds': 1}
                        if not verdict.passed:
                            result['status'] = 'rejected'
                    result['selection'] = 'tests' if task.checks else 'format_only'
                    return result

                return _run

            runners = [_make_runner(i) for i in range(args.speculative_drafts)]
            racer = SpeculativeRacer()
            result = racer.run(runners)
        else:
            overrides = {}
            if args.endpoint:
                overrides["endpoint"] = args.endpoint
            if args.num_ctx is not None:
                overrides["num_ctx"] = args.num_ctx
            if getattr(args, "model", None):
                overrides["model"] = args.model
            for name in ('think', 'num_predict'):
                if getattr(args, name, None) is not None:
                    overrides[name] = getattr(args, name)
            profile = get_profile(args.profile, **overrides)
            from dataclasses import replace
            def controller_factory(index):
                sampled = profile if index == 0 else replace(profile,
                    temperature=(0.2, 0.5, 0.8)[(index - 1) % 3], seed=(profile.seed or 0) + index)
                return Controller(build_client(sampled), args.workspace, max_turns=args.max_turns,
                                  max_repair_rounds=repair_rounds, system_contract=profile.system_contract,
                                  recover_edits_json=recover_edits_json, recover_check_quotes=recover_check_quotes,
                                  direct_edits=direct_edits)
            result = run_quality(task, controller_factory, samples=samples, strategy=strategy,
                                 max_model_calls=max_model_calls)
            if args.apply and result.get('status') == 'accepted' and result.get('patch'):
                applied = mediated_apply(Path(args.workspace), result['patch'], task, audit=result.get('audit'))
                result.update({key: value for key, value in applied.items() if key != 'risks'})
                result.setdefault('risks', []).extend(applied.get('risks', []))
    except OllamaError as error:
        # Normalize to the shared diagnosis vocabulary used by doctor/MCP verify.
        payload = backend_error_payload(error)
        append_stats(
            default_stats_path(),
            {"status": "failed", "error": {"kind": payload["error"]["kind"]}},
            model=getattr(args, "model", None) or args.profile,
        )
        print(json.dumps(payload, ensure_ascii=True, indent=2))
        return 1
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as error:
        print(json.dumps({"status": "failed", "error": {"kind": "input", "message": str(error)}}, ensure_ascii=True, indent=2))
        return 1
    result = _normalize_cli_result(result)
    append_stats(
        default_stats_path(),
        result,
        model=getattr(args, "model", None) or args.profile,
        latency_ns=time.monotonic_ns() - started_ns,
    )
    _annotate_backend_error(result)
    _persist_proposal(result, task.id)
    print(json.dumps(result, ensure_ascii=True, indent=2))
    return 0 if result.get("status") == "accepted" else 1


def _handle_decompose(args: argparse.Namespace) -> int:
    try:
        task = load_task_input(args.task, getattr(args, "task_file", None))
        budget = TaskBudget(
            max_files=args.budget_files,
            max_context_bytes=args.budget_bytes,
            max_checks=args.budget_checks,
        )
        pre = preflight(task, budget)
        if args.strategy == "per_file":
            children = PER_FILE.split(task, budget)
        else:
            children = BY_FILES.split(task, budget)
        payload = {
            "task_id": task.id,
            "preflight": {
                "accepted": pre.accepted,
                "reason": pre.reason,
                "issues": list(pre.issues),
            },
            "strategy": args.strategy,
            "count": len(children),
            "children": [c.as_dict() for c in children],
        }
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as error:
        print(json.dumps({"status": "failed", "error": {"kind": "input", "message": str(error)}}, ensure_ascii=False, indent=2))
        return 2
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if payload["children"] else 1


def _handle_profiles(args: argparse.Namespace) -> int:
    action = getattr(args, "profile_action", "list") or "list"
    if action == "get":
        if not args.name:
            print(json.dumps({"error": "profile name required for 'get'"}, ensure_ascii=False))
            return 2
        try:
            prof = get_profile(args.name)
            print(json.dumps(prof.__dict__, ensure_ascii=False, indent=2))
            return 0
        except ValueError as error:
            print(json.dumps({"error": str(error)}, ensure_ascii=False))
            return 1

    # list
    profile_names = list_profiles()
    installed_map: dict[str, bool] = {}
    if args.check_ollama:
        try:
            c = build_client(get_profile("qwen2.5-1.5b", endpoint=args.endpoint))
            tags = c.available_models().get("models", [])
            tag_names = {t.get("name") for t in tags if isinstance(t, dict) and "name" in t}
            for p_name in profile_names:
                p_obj = get_profile(p_name)
                installed_map[p_name] = p_obj.model in tag_names
        except Exception:
            pass

    items = []
    for p_name in profile_names:
        p_obj = get_profile(p_name)
        item = {
            "name": p_name,
            "model": p_obj.model,
            "provider": getattr(p_obj, "provider", "ollama"),
            "num_ctx": p_obj.num_ctx,
            "num_predict": p_obj.num_predict,
            "max_context_length": p_obj.max_context_length,
            "policy_context_cap": p_obj.max_context_length,
            "model_context_limit": p_obj.model_context_limit,
            "think": p_obj.think,
        }
        if args.check_ollama:
            item["installed_locally"] = installed_map.get(p_name, False)
        items.append(item)

    if args.json:
        print(json.dumps({"profiles": items}, ensure_ascii=False, indent=2))
    else:
        print(f"{'PROFILE':<25} {'MODEL':<35} {'CTX':<8} {'THINK':<6}")
        print("-" * 76)
        for it in items:
            print(f"{it['name']:<25} {it['model']:<35} {it['num_ctx']:<8} {str(it['think']):<6}")
    return 0


def _handle_memory(args: argparse.Namespace) -> int:
    action = getattr(args, "memory_action", "status")
    try:
        profile = get_profile(args.profile, endpoint=args.endpoint)
        client = build_client(profile)
        manager = ModelMemoryManager(client)
        if action == "unload":
            if not args.model:
                print(json.dumps({"error": "model name required for 'unload'"}, ensure_ascii=False))
                return 2
            snapshot = manager.unload_model(args.model)
        elif action == "unload-all":
            snapshot = manager.unload_all()
        elif action == "enforce":
            if args.limit is None:
                print(json.dumps({"error": "--limit required for 'enforce'"}, ensure_ascii=False))
                return 2
            snapshot = manager.enforce_limit(args.limit, keep=tuple(args.keep or []))
        else:
            snapshot = manager.snapshot()
        res = {"status": "memory_reconciled", "action": action, "memory": snapshot.as_dict()}
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    except Exception as error:
        print(json.dumps({"status": "failed", "error": str(error)}, ensure_ascii=False, indent=2))
        return 1


def _handle_calibrate(args: argparse.Namespace) -> int:
    try:
        overrides = {}
        if args.endpoint:
            overrides["endpoint"] = args.endpoint
        profile = get_profile(args.profile, **overrides)
        client = build_client(profile)
        report = calibrate_for_model(
            client,
            profile.model,
            vram_budget_bytes=args.vram_bytes,
            per_worker_context_bytes=args.parallel_context_bytes,
        )
        print(json.dumps({"status": "calibrated", "report": report}, ensure_ascii=False, indent=2))
        return 0
    except Exception as error:
        print(json.dumps({"status": "failed", "error": str(error)}, ensure_ascii=False, indent=2))
        return 1


def _handle_apply(args: argparse.Namespace) -> int:
    if args.patch_file:
        patch = Path(args.patch_file).read_text(encoding="utf-8-sig")
    elif args.patch:
        patch = args.patch
    else:
        print(json.dumps({"error": "--patch or --patch-file is required"}, ensure_ascii=False))
        return 2

    workspace = Path(args.workspace).resolve()
    try:
        # TaskEnvelope owns the policy checks (non-empty, workspace-relative
        # scope), so a caller mistake surfaces as one JSON error, not a traceback.
        task = TaskEnvelope(
            id="cli-apply",
            goal="apply reviewed patch",
            files=tuple(args.files),
            checks=tuple(args.checks),
            allow_test_edits=bool(getattr(args, "allow_test_edits", False)),
            test_files=tuple(getattr(args, "test_files", None) or ()),
        )
    except ValueError as error:
        res = {"status": "rejected", "error": {"kind": "apply_policy", "message": str(error)}, "applied": False}
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 1

    result = _normalize_cli_result(mediated_apply(workspace, patch, task))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("applied") is True else 1
