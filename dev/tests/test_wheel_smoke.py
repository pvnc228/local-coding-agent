"""Tests for dev/tools/smoke_wheel.py (S59)."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SMOKE_PATH = REPO / "dev" / "tools" / "smoke_wheel.py"
_SPEC = importlib.util.spec_from_file_location("smoke_wheel_under_test", SMOKE_PATH)
smoke = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = smoke
assert _SPEC.loader is not None
_SPEC.loader.exec_module(smoke)


def _fake_pe(path: Path) -> Path:
    data = bytearray(2048)
    data[:2] = b"MZ"
    struct.pack_into("<I", data, 0x3C, 64)
    data[64:68] = b"PE\x00\x00"
    path.write_bytes(bytes(data))
    return path


def _fake_wheel(path: Path, *, docs: list[str], version: str) -> Path:
    assets = (
        "local_coding_agent/desktop/assets/tailwind.css",
        "local_coding_agent/desktop/assets/lucide.min.js",
    )
    modules = (
        "local_coding_agent/desktop/app.py",
        "local_coding_agent/help_docs.py",
        "local_coding_agent/mcp_server.py",
    )
    with zipfile.ZipFile(path, "w") as archive:
        for name in assets:
            archive.writestr(name, "asset")
        for name in modules:
            archive.writestr(name, "module")
        for doc in docs:
            archive.writestr(f"local_coding_agent/docs/{doc}", "# Doc\n")
        archive.writestr(
            f"local_coding_agent-{version}.dist-info/METADATA",
            f"Metadata-Version: 2.1\nName: local-coding-agent\nVersion: {version}\n",
        )
    return path


def test_repo_version_and_expected_docs_match_package():
    init_text = (REPO / "local_coding_agent" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'^__version__\s*=\s*"([^"]+)"', init_text, re.MULTILINE)
    assert match
    assert smoke.repo_version(REPO) == match.group(1)
    docs = smoke.expected_docs(REPO)
    assert "quickstart" in docs and "faq" in docs
    assert docs == sorted(docs)


def test_inspect_wheel_uses_verifier_from_target_repo(tmp_path):
    repo = tmp_path / "other-repo"
    (repo / "dev" / "tools").mkdir(parents=True)
    (repo / "local_coding_agent" / "docs").mkdir(parents=True)
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "other"\nversion = "9.9.9"\n', encoding="utf-8"
    )
    (repo / "local_coding_agent" / "docs" / "only.md").write_text("# Only\n", encoding="utf-8")
    shutil.copy2(
        REPO / "dev" / "tools" / "verify_wheel_assets.py",
        repo / "dev" / "tools" / "verify_wheel_assets.py",
    )

    wheel = _fake_wheel(tmp_path / "other.whl", docs=["only.md"], version="9.9.9")
    info = smoke.inspect_wheel(wheel, repo, "9.9.9")
    assert info["docs"] == ["only.md"]

    actual_docs = [
        path.name for path in sorted((REPO / "local_coding_agent" / "docs").glob("*.md"))
    ]
    wrong_wheel = _fake_wheel(tmp_path / "wrong-repo.whl", docs=actual_docs, version="9.9.9")
    with pytest.raises(smoke.SmokeError, match="only.md"):
        smoke.inspect_wheel(wrong_wheel, repo, "9.9.9")


def test_inspect_wheel_accepts_complete_wheel_and_reports_missing_doc(tmp_path):
    version = smoke.repo_version(REPO)
    doc_names = [path.name for path in sorted((REPO / "local_coding_agent" / "docs").glob("*.md"))]
    complete = _fake_wheel(tmp_path / "complete.whl", docs=doc_names, version=version)
    info = smoke.inspect_wheel(complete, REPO, version)
    assert info["version"] == version
    assert info["docs"] == sorted(doc_names)
    assert info["sha256"]

    partial = _fake_wheel(tmp_path / "partial.whl", docs=doc_names[1:], version=version)
    with pytest.raises(smoke.SmokeError, match="missing"):
        smoke.inspect_wheel(partial, REPO, version)

    wrong_version = _fake_wheel(tmp_path / "wrong.whl", docs=doc_names, version="0.0.0")
    with pytest.raises(smoke.SmokeError, match="version"):
        smoke.inspect_wheel(wrong_version, REPO, version)


def test_inspect_installer_validates_pe_name_and_version(tmp_path):
    version = smoke.repo_version(REPO)
    good = _fake_pe(tmp_path / f"Local AI Coding Harness_{version}_x64-setup.exe")
    info = smoke.inspect_installer(good, version)
    assert info["ok"] is True
    assert info["status"] == "metadata_ok"
    assert info["pe_header"] is True
    assert info["version_matches"] is True

    stale = _fake_pe(tmp_path / "Local AI Coding Harness_0.0.1_x64-setup.exe")
    stale_info = smoke.inspect_installer(stale, version)
    assert stale_info["ok"] is False
    assert stale_info["status"] == "stale_version"

    bad_name = _fake_pe(tmp_path / "installer.exe")
    assert smoke.inspect_installer(bad_name, version)["status"] == "invalid_name"

    not_pe = tmp_path / f"Local AI Coding Harness_{version}_x64-setup.exe"
    not_pe.write_bytes(b"not a pe file" + b"x" * 2048)
    assert smoke.inspect_installer(not_pe, version)["status"] == "invalid_pe"

    missing = tmp_path / "missing-dir" / f"Local AI Coding Harness_{version}_x64-setup.exe"
    assert smoke.inspect_installer(missing, version)["status"] == "missing"


def test_check_installer_explicit_and_auto_discovered(tmp_path):
    version = smoke.repo_version(REPO)
    good = _fake_pe(tmp_path / f"Local AI Coding Harness_{version}_x64-setup.exe")
    explicit_ok = smoke.check_installer(tmp_path, version, good)
    assert explicit_ok["status"] == "skipped"
    assert explicit_ok["data"]["ok"] is True
    assert "instruction" in explicit_ok

    stale = _fake_pe(tmp_path / "Local AI Coding Harness_0.0.1_x64-setup.exe")
    explicit_stale = smoke.check_installer(tmp_path, version, stale)
    assert explicit_stale["status"] == "failed"
    assert "stale_version" in explicit_stale["detail"]

    repo = tmp_path / "repo"
    nsis = repo / "src-tauri" / "target" / "release" / "bundle" / "nsis"
    nsis.mkdir(parents=True)
    _fake_pe(nsis / "Local AI Coding Harness_0.0.1_x64-setup.exe")
    auto = smoke.check_installer(repo, version, None)
    assert auto["status"] == "skipped"
    assert auto["data"]["status"] == "stale_version"

    empty_repo = tmp_path / "empty-repo"
    empty_repo.mkdir()
    missing = smoke.check_installer(empty_repo, version, None)
    assert missing["status"] == "skipped"
    assert "no built NSIS installer" in missing["detail"]


def test_sandbox_env_isolates_child_processes(tmp_path, monkeypatch):
    home = tmp_path / "home"
    for key, value in {
        "PIP_TARGET": str(tmp_path / "target"),
        "PIP_USER": "1",
        "PIP_PREFIX": str(tmp_path / "prefix"),
        "PIP_CONFIG_FILE": str(tmp_path / "pip.conf"),
        "PIP_INDEX_URL": "https://example.invalid/simple",
        "PIP_EXTRA_INDEX_URL": "https://example.invalid/extra",
        "PYTHONPATH": str(REPO),
        "HTTP_PROXY": "http://127.0.0.1:9",
        "HTTPS_PROXY": "http://127.0.0.1:9",
        "MY_SECRET_TOKEN": "do-not-leak",
    }.items():
        monkeypatch.setenv(key, value)

    env = smoke._sandbox_env(home)
    temp_dir = home / "Temp"
    assert temp_dir.is_dir()
    for key in (
        "PIP_TARGET",
        "PIP_USER",
        "PIP_PREFIX",
        "PIP_CONFIG_FILE",
        "PIP_INDEX_URL",
        "PIP_EXTRA_INDEX_URL",
        "PYTHONPATH",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "MY_SECRET_TOKEN",
    ):
        assert key not in env
    for key in ("TEMP", "TMP", "TMPDIR"):
        assert env[key] == str(temp_dir)
    assert env["PYTHONNOUSERSITE"] == "1"

    keys = [
        "TEMP", "TMP", "TMPDIR", "PYTHONNOUSERSITE", "PIP_NO_INDEX",
        "PYTHONPATH", "PIP_TARGET", "PIP_USER", "PIP_INDEX_URL",
        "PIP_EXTRA_INDEX_URL", "HTTP_PROXY", "MY_SECRET_TOKEN",
    ]
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json, os, tempfile; print(json.dumps({"
            "**{k: os.environ.get(k) for k in %r}, 'tempdir': tempfile.gettempdir()}))" % keys,
        ],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert child.returncode == 0, child.stderr
    seen = json.loads(child.stdout)
    for key in ("TEMP", "TMP", "TMPDIR"):
        assert seen[key] == str(temp_dir)
    assert Path(seen["tempdir"]).resolve() == temp_dir.resolve()
    assert seen["PYTHONNOUSERSITE"] == "1"
    assert seen["PIP_NO_INDEX"] == "1"
    for key in (
        "PYTHONPATH", "PIP_TARGET", "PIP_USER", "PIP_INDEX_URL",
        "PIP_EXTRA_INDEX_URL", "HTTP_PROXY", "MY_SECRET_TOKEN",
    ):
        assert seen[key] is None


def test_require_installer_policy(tmp_path):
    version = smoke.repo_version(REPO)
    empty_repo = tmp_path / "empty-repo"
    empty_repo.mkdir()
    assert smoke.check_installer(empty_repo, version, None)["status"] == "skipped"
    required_missing = smoke.check_installer(empty_repo, version, None, require=True)
    assert required_missing["status"] == "failed"
    assert "--require-installer" in required_missing["detail"]

    stale_repo = tmp_path / "stale-repo"
    nsis = stale_repo / "src-tauri" / "target" / "release" / "bundle" / "nsis"
    nsis.mkdir(parents=True)
    _fake_pe(nsis / "Local AI Coding Harness_0.0.1_x64-setup.exe")
    assert smoke.check_installer(stale_repo, version, None)["status"] == "skipped"
    required_stale = smoke.check_installer(stale_repo, version, None, require=True)
    assert required_stale["status"] == "failed"
    assert "stale_version" in required_stale["detail"]

    good_repo = tmp_path / "good-repo"
    nsis_good = good_repo / "src-tauri" / "target" / "release" / "bundle" / "nsis"
    nsis_good.mkdir(parents=True)
    _fake_pe(nsis_good / f"Local AI Coding Harness_{version}_x64-setup.exe")
    required_ok = smoke.check_installer(good_repo, version, None, require=True)
    assert required_ok["status"] == "skipped"
    assert required_ok["data"]["ok"] is True
    assert required_ok["data"]["required"] is True
    assert "required installer metadata OK" in required_ok["detail"]
    assert "/S" in required_ok["instruction"]
    assert "help-docs --json" in required_ok["instruction"]


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    stat = Path(f"/proc/{pid}/stat")
    if stat.exists():
        try:
            return stat.read_text().split()[2] != "Z"
        except OSError:
            pass
    return True


def test_run_timeout_kills_process_tree(tmp_path):
    script = tmp_path / "spawn_tree.py"
    script.write_text(
        "import os, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "Path(sys.argv[1]).write_text(f'{os.getpid()} {child.pid}', encoding='ascii')\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    env = smoke._sandbox_env(tmp_path / "home")
    pidfile = tmp_path / "pids.txt"
    with pytest.raises(smoke.SmokeError, match="timed out"):
        smoke._run(
            [sys.executable, str(script), str(pidfile)],
            cwd=tmp_path,
            env=env,
            timeout=2.5,
        )
    pids = [int(value) for value in pidfile.read_text(encoding="ascii").split()]
    assert len(pids) == 2
    deadline = time.time() + 3.0
    while time.time() < deadline and any(_pid_alive(pid) for pid in pids):
        time.sleep(0.05)
    assert not any(_pid_alive(pid) for pid in pids), pids


def test_cli_help_documents_require_installer_flag(capsys):
    with pytest.raises(SystemExit) as stop:
        smoke.main(["--help"])
    assert stop.value.code == 0
    output = capsys.readouterr().out
    assert "--require-installer" in output
    assert "--installer" in output


def test_wheel_build_supported_requires_setuptools(monkeypatch):
    real_find_spec = importlib.util.find_spec

    def without_setuptools(name):
        if name == "setuptools":
            return None
        if name in ("build", "wheel"):
            return object()
        return real_find_spec(name)

    monkeypatch.setattr(smoke.importlib.util, "find_spec", without_setuptools)
    supported, reason = smoke.wheel_build_supported()
    assert supported is False
    assert "setuptools" in reason

    def pip_wheel_fallback(name):
        if name == "build":
            return None
        if name in ("setuptools", "wheel"):
            return object()
        return real_find_spec(name)

    monkeypatch.setattr(smoke.importlib.util, "find_spec", pip_wheel_fallback)
    supported, reason = smoke.wheel_build_supported()
    assert supported is True
    assert reason == "pip wheel"

    def nothing_installed(name):
        if name in ("build", "setuptools", "wheel"):
            return None
        return real_find_spec(name)

    monkeypatch.setattr(smoke.importlib.util, "find_spec", nothing_installed)
    supported, reason = smoke.wheel_build_supported()
    assert supported is False
    assert "setuptools" in reason


def test_cli_rejects_non_repo(tmp_path, capsys):
    assert smoke.main(["--repo", str(tmp_path)]) == 2
    assert "not a repository root" in capsys.readouterr().err


def test_provided_wheel_missing_and_wrong_suffix(monkeypatch, tmp_path):
    def fail_build(*args, **kwargs):
        raise AssertionError("build_wheel must not be called with --wheel")

    monkeypatch.setattr(smoke, "build_wheel", fail_build)
    missing = tmp_path / "missing.whl"
    report = smoke.run_smoke(REPO, wheel=missing)
    assert report["wheel_source"] == "provided"
    assert report["checks"][0]["name"] == "wheel_build"
    assert report["checks"][0]["status"] == "failed"
    assert "does not exist" in report["checks"][0]["detail"]

    wrong_suffix = tmp_path / "artifact.zip"
    wrong_suffix.write_bytes(b"not a wheel")
    report = smoke.run_smoke(REPO, wheel=wrong_suffix)
    assert report["checks"][0]["status"] == "failed"
    assert "not a .whl" in report["checks"][0]["detail"]


def test_provided_wheel_skips_build_and_reports_source(monkeypatch, tmp_path):
    wheel = tmp_path / "local_coding_agent-1.2.0-py3-none-any.whl"
    wheel.write_bytes(b"placeholder")

    def fail_build(*args, **kwargs):
        raise AssertionError("build_wheel must not be called with --wheel")

    monkeypatch.setattr(smoke, "build_wheel", fail_build)
    monkeypatch.setattr(
        smoke,
        "inspect_wheel",
        lambda path, repo, version: {
            "name": path.name,
            "size": path.stat().st_size,
            "sha256": "abc",
            "version": version,
            "docs": ["x.md"],
            "assets": [],
            "sidecar_note": "",
        },
    )

    def stop_after_wheel(*args, **kwargs):
        raise smoke.SmokeError("stop after wheel")

    monkeypatch.setattr(smoke, "create_venv", stop_after_wheel)
    report = smoke.run_smoke(REPO, wheel=wheel)
    assert report["wheel_source"] == "provided"
    assert report["checks"][0]["name"] == "wheel_build"
    assert report["checks"][0]["status"] == "ok"
    assert "provided wheel" in report["checks"][0]["detail"]
    assert report["checks"][-1]["name"] == "venv_install"
    assert report["checks"][-1]["status"] == "failed"


def test_provided_relative_wheel_is_resolved_before_install(monkeypatch, tmp_path):
    cwd = tmp_path / "runner"
    cwd.mkdir()
    wheel = cwd / "local_coding_agent-1.2.0-py3-none-any.whl"
    wheel.write_bytes(b"placeholder")
    monkeypatch.chdir(cwd)
    seen: dict[str, Path] = {}

    def fail_build(*args, **kwargs):
        raise AssertionError("build_wheel must not be called with --wheel")

    def fake_inspect(path, repo, version):
        seen["inspect"] = path
        return {
            "name": path.name,
            "size": path.stat().st_size,
            "sha256": "abc",
            "version": version,
            "docs": ["x.md"],
            "assets": [],
            "sidecar_note": "",
        }

    def fake_create_venv(*args, **kwargs):
        return tmp_path / "fake-venv-python"

    def fake_install(venv_python, wheel_arg, repo, sandbox, env):
        seen["install"] = wheel_arg
        raise smoke.SmokeError("stop after install capture")

    monkeypatch.setattr(smoke, "build_wheel", fail_build)
    monkeypatch.setattr(smoke, "inspect_wheel", fake_inspect)
    monkeypatch.setattr(smoke, "create_venv", fake_create_venv)
    monkeypatch.setattr(smoke, "install_wheel", fake_install)
    report = smoke.run_smoke(REPO, wheel=Path(wheel.name))
    assert report["wheel_source"] == "provided"
    assert report["checks"][0]["status"] == "ok"
    assert seen["inspect"].is_absolute()
    assert seen["inspect"] == wheel.resolve()
    assert seen["install"].is_absolute()
    assert seen["install"] == wheel.resolve()


def test_repo_plus_wheel_uses_target_repo_verifier(monkeypatch, tmp_path):
    repo = tmp_path / "other-repo"
    (repo / "dev" / "tools").mkdir(parents=True)
    (repo / "local_coding_agent" / "docs").mkdir(parents=True)
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "other"\nversion = "9.9.9"\n', encoding="utf-8"
    )
    (repo / "local_coding_agent" / "docs" / "only.md").write_text("# Only\n", encoding="utf-8")
    shutil.copy2(
        REPO / "dev" / "tools" / "verify_wheel_assets.py",
        repo / "dev" / "tools" / "verify_wheel_assets.py",
    )
    wheel = _fake_wheel(tmp_path / "other.whl", docs=["only.md"], version="9.9.9")

    def fail_build(*args, **kwargs):
        raise AssertionError("build_wheel must not be called with --wheel")

    def stop_after_wheel(*args, **kwargs):
        raise smoke.SmokeError("stop after wheel")

    monkeypatch.setattr(smoke, "build_wheel", fail_build)
    monkeypatch.setattr(smoke, "create_venv", stop_after_wheel)
    report = smoke.run_smoke(repo, wheel=wheel)
    assert report["wheel_source"] == "provided"
    assert report["checks"][0]["status"] == "ok"
    assert report["wheel"]["docs"] == ["only.md"]
    assert report["expected_docs"] == ["only"]


def test_format_summary_prints_instruction_for_failed_check():
    report = {
        "ok": False,
        "repo": "r",
        "version": "1.2.0",
        "python": "3.13.3",
        "checks": [
            {
                "name": "installer",
                "status": "failed",
                "detail": "installer check failed",
                "data": {"instruction": "run these VM steps"},
            }
        ],
    }
    text = smoke.format_summary(report)
    assert "[fail] installer: installer check failed" in text
    assert "instruction: run these VM steps" in text


def _smoke_env(isolated_temp: Path) -> dict[str, str]:
    isolated_temp.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    for key in ("TEMP", "TMP", "TMPDIR"):
        env[key] = str(isolated_temp)
    return env


def _assert_temp_clean(isolated_temp: Path) -> None:
    leftovers = sorted(str(path.relative_to(isolated_temp)) for path in isolated_temp.rglob("*"))
    assert leftovers == [], f"smoke left files in its isolated temp dir: {leftovers}"


def test_smoke_wheel_end_to_end_installed_from_wheel(tmp_path):
    supported, tool = smoke.wheel_build_supported()
    if not supported:
        pytest.skip(f"wheel build unavailable in this environment: {tool}")
    if importlib.util.find_spec("mcp") is None:
        pytest.skip("mcp dependency is unavailable in this environment")
    isolated_temp = tmp_path / "smoke-temp"
    env = _smoke_env(isolated_temp)
    completed = subprocess.run(
        [sys.executable, str(SMOKE_PATH), "--json"],
        cwd=str(REPO),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )
    assert completed.returncode == 0, (
        completed.stdout[-3000:] + "\n" + completed.stderr[-2000:]
    )
    report = json.loads(completed.stdout)
    assert report["ok"] is True
    assert report["wheel_source"] == "built"
    checks = {check["name"]: check for check in report["checks"]}
    for name in ("wheel_build", "venv_install", "cli", "mcp", "sidecar_help"):
        assert checks[name]["status"] == "ok", (name, checks.get(name))
    assert checks["installer"]["status"] == "skipped"
    assert report["require_installer"] is False
    version = smoke.repo_version(REPO)
    docs = smoke.expected_docs(REPO)
    assert report["wheel"]["version"] == version
    assert len(report["wheel"]["docs"]) == len(docs)
    assert report["cli"]["docs"] == docs
    assert report["cli"]["version"] == version
    assert "delegate_code" in report["mcp"]["tools"]
    assert report["sidecar"]["docs"] == docs
    assert report["sidecar"]["version"] == version
    assert report["sidecar"]["exit_code"] == 0
    assert str(REPO).casefold() not in report["venv"]["module_file"].casefold()
    _assert_temp_clean(isolated_temp)


def test_smoke_wheel_with_provided_built_wheel(tmp_path):
    supported, tool = smoke.wheel_build_supported()
    if not supported:
        pytest.skip(f"wheel build unavailable in this environment: {tool}")
    if importlib.util.find_spec("mcp") is None:
        pytest.skip("mcp dependency is unavailable in this environment")
    workdir = tmp_path / "build-work"
    build_env = smoke._sandbox_env(tmp_path / "build-home")
    wheel = smoke.build_wheel(REPO, workdir, build_env)
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    isolated_temp = tmp_path / "smoke-temp"
    env = _smoke_env(isolated_temp)
    completed = subprocess.run(
        [sys.executable, str(SMOKE_PATH), "--json", "--wheel", wheel.name],
        cwd=str(wheel.parent),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )
    assert completed.returncode == 0, (
        completed.stdout[-3000:] + "\n" + completed.stderr[-2000:]
    )
    report = json.loads(completed.stdout)
    assert report["ok"] is True
    assert report["wheel_source"] == "provided"
    assert report["wheel"]["sha256"] == digest
    checks = {check["name"]: check for check in report["checks"]}
    for name in ("wheel_build", "venv_install", "cli", "mcp", "sidecar_help"):
        assert checks[name]["status"] == "ok", (name, checks.get(name))
    assert checks["wheel_build"]["data"]["source"] == "provided"
    assert checks["installer"]["status"] == "skipped"
    _assert_temp_clean(isolated_temp)
