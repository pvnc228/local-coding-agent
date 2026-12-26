"""Installed-wheel and optional Windows installer smoke (S59).

Builds a wheel from the current working tree inside a temporary directory, checks
the wheel assets/Help documents, installs it into an isolated temp venv (using
system site-packages only for already-installed runtime dependencies), and runs
the installed package from outside the repository:

* CLI ``--help`` and JSON ``help-docs`` output;
* real ``serve-mcp`` initialize + ``tools/list`` handshake (no model backend);
* installed Desktop headless sidecar readiness and ``/api/help`` endpoints.

No network, Ollama or llama-server is used. All build/install/sandbox files are
removed on exit. A Windows NSIS installer is inspected when present; actual
silent installation/launching is intentionally left as an explicit skip with
instructions because it mutates the host (Start Menu shortcuts, registry).
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import queue
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
DEFAULT_REPO = TOOLS_DIR.parents[1]
_INSTALLER_RE = re.compile(
    r"^Local AI Coding Harness_(?P<version>[^_]+)_x64-setup\.exe$"
)


class SmokeError(RuntimeError):
    """A required smoke check failed."""


def repo_version(repo: Path) -> str:
    text = (repo / "pyproject.toml").read_text(encoding="utf-8-sig")
    match = re.search(r'^version\s*=\s*"([^"]+)"\s*$', text, re.MULTILINE)
    if not match:
        raise SmokeError(f"version not found in {repo / 'pyproject.toml'}")
    return match.group(1)


def expected_docs(repo: Path) -> list[str]:
    docs = sorted(
        path.stem.lower() for path in (repo / "local_coding_agent" / "docs").glob("*.md")
    )
    if not docs:
        raise SmokeError(f"no Help documents found in {repo / 'local_coding_agent' / 'docs'}")
    return docs


def _load_wheel_verifier(repo: Path):
    path = Path(repo).resolve() / "dev" / "tools" / "verify_wheel_assets.py"
    if not path.is_file():
        raise SmokeError(f"wheel verifier missing in repository: {path}")
    spec = importlib.util.spec_from_file_location("_lca_verify_wheel_assets", path)
    if spec is None or spec.loader is None:
        raise SmokeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def wheel_build_supported() -> tuple[bool, str]:
    has_build = importlib.util.find_spec("build") is not None
    has_setuptools = importlib.util.find_spec("setuptools") is not None
    has_wheel = importlib.util.find_spec("wheel") is not None
    if has_build and has_setuptools and has_wheel:
        return True, "python -m build"
    if has_setuptools and has_wheel:
        return True, "pip wheel"
    if has_build and not has_setuptools:
        return (
            False,
            "python -m build --no-isolation requires setuptools (and wheel) in the current environment",
        )
    return False, "wheel build requires setuptools and wheel (and optionally build)"


def _sandbox_env(home: Path) -> dict[str, str]:
    """Allowlisted child environment: no ambient tokens, PIP_* or repo paths."""
    allowed = (
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "OS",
        "PROCESSOR_ARCHITECTURE",
        "NUMBER_OF_PROCESSORS",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
    )
    env = {key: os.environ[key] for key in allowed if os.environ.get(key)}
    temp_dir = home / "Temp"
    for directory in (
        home,
        temp_dir,
        home / "AppData" / "Roaming",
        home / "AppData" / "Local",
        home / ".config",
        home / ".cache",
    ):
        directory.mkdir(parents=True, exist_ok=True)
    env.update(
        {
            "HOME": str(home),
            "USERPROFILE": str(home),
            "APPDATA": str(home / "AppData" / "Roaming"),
            "LOCALAPPDATA": str(home / "AppData" / "Local"),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_CACHE_HOME": str(home / ".cache"),
            "TEMP": str(temp_dir),
            "TMP": str(temp_dir),
            "TMPDIR": str(temp_dir),
            "PYTHONNOUSERSITE": "1",
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PIP_DISABLE_PIP_VERSION_CHECK": "1",
            "PIP_NO_INPUT": "1",
            "PIP_NO_INDEX": "1",
        }
    )
    if os.name == "nt":
        drive = home.drive or "C:"
        env["HOMEDRIVE"] = drive
        env["HOMEPATH"] = str(home)[len(drive):]
    return env


def _process_group_kwargs() -> dict[str, Any]:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
    return {"start_new_session": True}


def _kill_process_tree(
    pid: int,
    proc: subprocess.Popen | None = None,
    *,
    timeout: float = 5.0,
) -> None:
    """Kill a spawned process and its descendants on Windows and POSIX."""
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        try:
            os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    if proc is not None and proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            pass


def _run(
    command: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout: float,
) -> subprocess.CompletedProcess[str]:
    try:
        proc = subprocess.Popen(
            command,
            cwd=str(cwd),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            **_process_group_kwargs(),
        )
    except OSError as error:
        raise SmokeError(f"failed to run command {' '.join(command)}: {error}") from error
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as error:
        _kill_process_tree(proc.pid, proc, timeout=5.0)
        try:
            proc.communicate(timeout=2.0)
        except (subprocess.TimeoutExpired, OSError, ValueError):
            pass
        raise SmokeError(f"command timed out after {timeout}s: {' '.join(command)}") from error
    return subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)


def _copy_wheel_source(repo: Path, destination: Path) -> None:
    for name in ("pyproject.toml", "README.md", "LICENSE"):
        source = repo / name
        if source.is_file():
            shutil.copy2(source, destination / name)
    shutil.copytree(
        repo / "local_coding_agent",
        destination / "local_coding_agent",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".pytest_cache"),
    )


def build_wheel(repo: Path, workdir: Path, env: dict[str, str]) -> Path:
    supported, tool = wheel_build_supported()
    if not supported:
        raise SmokeError(f"wheel build unavailable: {tool}")
    source = workdir / "source"
    source.mkdir(parents=True)
    _copy_wheel_source(repo, source)
    dist = workdir / "dist"
    dist.mkdir()
    if tool == "python -m build":
        command = [
            sys.executable,
            "-m",
            "build",
            "--wheel",
            "--no-isolation",
            "--outdir",
            str(dist),
            str(source),
        ]
    else:
        command = [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            "--no-deps",
            "--no-build-isolation",
            "--no-index",
            "--disable-pip-version-check",
            "--wheel-dir",
            str(dist),
            str(source),
        ]
    completed = _run(command, cwd=workdir, env=env, timeout=240)
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()[-1500:]
        raise SmokeError(f"wheel build failed (exit {completed.returncode}): {detail}")
    wheels = sorted(dist.glob("*.whl"))
    if len(wheels) != 1:
        raise SmokeError(f"expected one built wheel, found {len(wheels)}: {wheels}")
    return wheels[0]


def inspect_wheel(wheel: Path, repo: Path, expected_version: str) -> dict[str, Any]:
    verifier = _load_wheel_verifier(repo)
    try:
        missing = verifier.verify_wheel(wheel)
    except (OSError, zipfile.BadZipFile) as error:
        raise SmokeError(f"cannot inspect wheel {wheel}: {error}") from error
    with zipfile.ZipFile(wheel) as archive:
        names = set(archive.namelist())
        metadata_names = [
            name
            for name in names
            if name.startswith("local_coding_agent-")
            and name.endswith(".dist-info/METADATA")
        ]
        metadata_version = None
        if metadata_names:
            metadata_text = archive.read(metadata_names[0]).decode("utf-8", errors="replace")
            match = re.search(r"^Version:\s*(.+)$", metadata_text, re.MULTILINE)
            metadata_version = match.group(1).strip() if match else None
    errors: list[str] = []
    expected_doc_paths = {
        f"local_coding_agent/docs/{path.name}"
        for path in (repo / "local_coding_agent" / "docs").glob("*.md")
    }
    missing_repo_docs = sorted(expected_doc_paths - names)
    if missing_repo_docs:
        errors.append(f"missing repo Help docs in wheel: {', '.join(missing_repo_docs)}")
    if missing:
        errors.append(f"missing wheel assets/docs: {', '.join(missing)}")
    for module_path in (
        "local_coding_agent/desktop/app.py",
        "local_coding_agent/help_docs.py",
        "local_coding_agent/mcp_server.py",
    ):
        if module_path not in names:
            errors.append(f"missing module in wheel: {module_path}")
    if metadata_version != expected_version:
        errors.append(
            f"wheel metadata version {metadata_version!r} != expected {expected_version!r}"
        )
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    if errors:
        raise SmokeError("; ".join(errors))
    return {
        "name": wheel.name,
        "size": wheel.stat().st_size,
        "sha256": digest,
        "version": metadata_version,
        "docs": sorted(
            name.rsplit("/", 1)[1]
            for name in names
            if name.startswith("local_coding_agent/docs/") and name.endswith(".md")
        ),
        "assets": sorted(
            name for name in names if name.startswith("local_coding_agent/desktop/assets/")
        ),
        "sidecar_note": "sidecar is a separate frozen external binary; wheel carries the desktop sidecar implementation and assets",
    }


def _venv_python(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def _venv_script(venv_dir: Path, name: str) -> Path:
    extension = ".exe" if os.name == "nt" else ""
    folder = "Scripts" if os.name == "nt" else "bin"
    return venv_dir / folder / f"{name}{extension}"


def _is_within(child: str | Path, parent: str | Path) -> bool:
    try:
        child_path = os.path.normcase(str(Path(child).resolve()))
        parent_path = os.path.normcase(str(Path(parent).resolve()))
        return os.path.commonpath([child_path, parent_path]) == parent_path
    except ValueError:
        return False


def create_venv(venv_dir: Path, sandbox: Path, env: dict[str, str]) -> Path:
    completed = _run(
        [sys.executable, "-m", "venv", "--system-site-packages", str(venv_dir)],
        cwd=sandbox,
        env=env,
        timeout=180,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()[-1200:]
        raise SmokeError(f"venv creation failed (exit {completed.returncode}): {detail}")
    python = _venv_python(venv_dir)
    if not python.is_file():
        raise SmokeError(f"venv python missing: {python}")
    return python


def install_wheel(venv_python: Path, wheel: Path, repo: Path, sandbox: Path, env: dict[str, str]) -> dict[str, Any]:
    completed = _run(
        [
            str(venv_python),
            "-m",
            "pip",
            "install",
            "--no-deps",
            "--no-index",
            "--force-reinstall",
            "--disable-pip-version-check",
            str(wheel),
        ],
        cwd=sandbox,
        env=env,
        timeout=180,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()[-1500:]
        raise SmokeError(f"wheel install failed (exit {completed.returncode}): {detail}")
    probe_code = (
        "import importlib.metadata, json, local_coding_agent, sys, sysconfig; "
        "print(json.dumps({'file': local_coding_agent.__file__, 'version': local_coding_agent.__version__, "
        "'dist_version': importlib.metadata.version('local-coding-agent'), "
        "'purelib': sysconfig.get_paths()['purelib'], 'executable': sys.executable}))"
    )
    probe = _run(
        [str(venv_python), "-c", probe_code],
        cwd=sandbox,
        env=env,
        timeout=60,
    )
    if probe.returncode != 0:
        detail = (probe.stderr or probe.stdout or "").strip()[-1000:]
        raise SmokeError(f"installed module probe failed (exit {probe.returncode}): {detail}")
    try:
        data = json.loads(probe.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError) as error:
        raise SmokeError(f"installed module probe returned invalid JSON: {probe.stdout[:500]}") from error
    module_file = Path(data["file"])
    if not _is_within(module_file, data["purelib"]):
        raise SmokeError(f"imported local_coding_agent is not from the venv wheel: {module_file}")
    if _is_within(module_file, repo):
        raise SmokeError(f"imported local_coding_agent still resolves to the repository: {module_file}")
    if data.get("dist_version") != data.get("version"):
        raise SmokeError(
            f"installed distribution version {data.get('dist_version')} != package version {data.get('version')}"
        )
    return {
        "python": str(Path(data["executable"]).resolve()),
        "module_file": str(module_file.resolve()),
        "purelib": str(Path(data["purelib"]).resolve()),
        "version": data["version"],
    }


def check_cli(
    cli: Path,
    *,
    sandbox: Path,
    env: dict[str, str],
    expected_version: str,
    docs: list[str],
) -> dict[str, Any]:
    if not cli.is_file():
        raise SmokeError(f"installed console script missing: {cli}")
    completed = _run([str(cli), "--help"], cwd=sandbox, env=env, timeout=60)
    if completed.returncode != 0:
        raise SmokeError(f"local-agent --help failed (exit {completed.returncode}): {completed.stderr[-800:]}")
    for marker in ("serve-mcp", "help-docs", "desktop"):
        if marker not in completed.stdout:
            raise SmokeError(f"local-agent --help output is missing {marker!r}")
    listed = _run([str(cli), "help-docs", "--json"], cwd=sandbox, env=env, timeout=60)
    if listed.returncode != 0:
        raise SmokeError(f"local-agent help-docs --json failed (exit {listed.returncode}): {listed.stderr[-800:]}")
    try:
        index = json.loads(listed.stdout)
    except ValueError as error:
        raise SmokeError(f"help-docs --json is not valid JSON: {listed.stdout[:500]}") from error
    slugs = sorted(
        doc["slug"]
        for section in index.get("sections", [])
        for doc in section.get("docs", [])
    )
    if slugs != docs:
        raise SmokeError(f"installed Help docs differ from source docs: {slugs} != {docs}")
    about = index.get("about") or {}
    if about.get("version") != expected_version:
        raise SmokeError(
            f"installed Help about version {about.get('version')!r} != {expected_version!r}"
        )
    read = _run([str(cli), "help-docs", "quickstart", "--json"], cwd=sandbox, env=env, timeout=60)
    if read.returncode != 0:
        raise SmokeError(f"local-agent help-docs quickstart failed (exit {read.returncode})")
    try:
        document = json.loads(read.stdout)
    except ValueError as error:
        raise SmokeError("help-docs quickstart --json returned invalid JSON") from error
    if not str(document.get("content", "")).strip():
        raise SmokeError("installed Help document quickstart has empty content")
    return {
        "docs": slugs,
        "version": about.get("version"),
        "license": about.get("license"),
        "help_doc_chars": len(str(document.get("content", ""))),
    }


_MCP_CHECK_SCRIPT = r'''
import json
import sys
from pathlib import Path

import local_coding_agent
from local_coding_agent.mcp_config import generate_mcp_config_dict, verify_mcp_config

workspace = Path(sys.argv[1])
config_path = Path(sys.argv[2])
home = Path(sys.argv[3])
config = generate_mcp_config_dict(workspace=workspace, profile="qwen3-8b-q6k")
entry = config["mcpServers"]["local-coding-agent"]
entry["env"] = {"HOME": str(home), "USERPROFILE": str(home)}
config_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
report = verify_mcp_config(
    client="claude",
    workspace=workspace,
    target_path=config_path,
    timeout=20,
    check_backend=False,
)
print(json.dumps({"module_file": local_coding_agent.__file__, "report": report}, ensure_ascii=False))
'''


def check_mcp(
    venv_python: Path,
    *,
    sandbox: Path,
    home: Path,
    env: dict[str, str],
    purelib: str,
) -> dict[str, Any]:
    workspace = sandbox / "mcp-workspace"
    workspace.mkdir()
    (workspace / "allowed.py").write_text("VALUE = 1\n", encoding="utf-8")
    script = sandbox / "mcp_check.py"
    script.write_text(_MCP_CHECK_SCRIPT, encoding="utf-8")
    config_path = sandbox / "claude_config.json"
    completed = _run(
        [str(venv_python), str(script), str(workspace), str(config_path), str(home)],
        cwd=sandbox,
        env=env,
        timeout=90,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()[-1500:]
        raise SmokeError(f"MCP handshake helper failed (exit {completed.returncode}): {detail}")
    try:
        payload = json.loads(completed.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError) as error:
        raise SmokeError(f"MCP handshake helper returned invalid JSON: {completed.stdout[:500]}") from error
    if not _is_within(payload.get("module_file", ""), purelib):
        raise SmokeError(f"MCP helper imported package outside venv wheel: {payload.get('module_file')}")
    report = payload.get("report") or {}
    if not report.get("ok") or report.get("stage") != "done":
        raise SmokeError(
            f"MCP handshake failed at stage {report.get('stage')!r}: {report.get('error') or report}"
        )
    tools = report.get("tools") or []
    if "delegate_code" not in tools:
        raise SmokeError(f"MCP tools/list missing delegate_code: {tools}")
    stages = [stage.get("stage") for stage in report.get("stages", [])]
    if "initialize" not in stages or "tools/list" not in stages:
        raise SmokeError(f"MCP handshake stages incomplete: {report.get('stages')}")
    return {
        "server": report.get("server"),
        "protocol": report.get("protocol"),
        "tools": tools,
        "stages": stages,
        "verifier_python": report.get("verifier_python"),
    }


def _read_line_with_timeout(proc: subprocess.Popen[str], timeout: float) -> str:
    result: queue.Queue[Any] = queue.Queue()

    def read() -> None:
        try:
            result.put(("line", proc.stdout.readline() if proc.stdout else ""))
        except Exception as error:  # pragma: no cover - defensive reader
            result.put(("error", error))

    thread = threading.Thread(target=read, daemon=True)
    thread.start()
    try:
        kind, value = result.get(timeout=timeout)
    except queue.Empty as error:
        raise SmokeError(f"headless sidecar did not print readiness within {timeout}s") from error
    if kind == "error":
        raise SmokeError(f"headless sidecar output read failed: {value}")
    return value


def _open_local(url: str, timeout: float = 10.0):
    # Never route the loopback sidecar check through an ambient HTTP proxy.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return opener.open(url, timeout=timeout)


def check_headless_sidecar(
    command_prefix: list[str],
    *,
    sandbox: Path,
    env: dict[str, str],
    expected_version: str,
    docs: list[str],
    name: str = "sidecar",
) -> dict[str, Any]:
    workspace = sandbox / f"{name}-workspace"
    workspace.mkdir(exist_ok=True)
    command = [
        *command_prefix,
        "desktop",
        "--headless",
        "--port",
        "0",
        "--workspace",
        str(workspace),
        "--exit-on-stdin-close",
    ]
    proc = subprocess.Popen(
        command,
        cwd=str(sandbox),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        **_process_group_kwargs(),
    )
    try:
        try:
            line = _read_line_with_timeout(proc, 25.0)
        except SmokeError:
            stderr = ""
            if proc.poll() is not None and proc.stderr:
                stderr = proc.stderr.read()[-1000:]
            raise SmokeError(f"{name} headless startup failed: {stderr}")
        if not line.strip():
            stderr = proc.stderr.read()[-1000:] if proc.stderr and proc.poll() is not None else ""
            raise SmokeError(f"{name} headless exited before readiness: {stderr}")
        try:
            ready = json.loads(line.strip().lstrip("\ufeff"))
        except ValueError as error:
            raise SmokeError(f"{name} headless readiness is not JSON: {line[:300]}") from error
        if ready.get("status") != "ready" or not str(ready.get("url", "")).startswith("http://127.0.0.1:"):
            raise SmokeError(f"{name} headless readiness record is invalid: {ready}")
        if Path(ready.get("workspace", "")).resolve() != workspace.resolve():
            raise SmokeError(f"{name} headless workspace mismatch: {ready.get('workspace')}")
        base = str(ready["url"]).rsplit("/app", 1)[0]
        try:
            with _open_local(f"{base}/api/help") as response:
                help_status = response.status
                help_payload = json.loads(response.read().decode("utf-8"))
            with _open_local(f"{base}/api/help/quickstart") as response:
                doc_status = response.status
                doc_payload = json.loads(response.read().decode("utf-8"))
            with _open_local(f"{base}/app") as response:
                app_status = response.status
                app_body = response.read()
        except Exception as error:
            raise SmokeError(f"{name} Help endpoint request failed: {error}") from error
        if help_status != 200 or doc_status != 200 or app_status != 200 or not app_body:
            raise SmokeError(
                f"{name} desktop endpoints returned statuses help={help_status} doc={doc_status} app={app_status}"
            )
        slugs = sorted(
            doc["slug"]
            for section in help_payload.get("sections", [])
            for doc in section.get("docs", [])
        )
        if slugs != docs:
            raise SmokeError(f"{name} /api/help docs differ from source docs: {slugs} != {docs}")
        about = help_payload.get("about") or {}
        if about.get("version") != expected_version:
            raise SmokeError(f"{name} /api/help version {about.get('version')!r} != {expected_version!r}")
        if not str(doc_payload.get("content", "")).strip():
            raise SmokeError(f"{name} /api/help/quickstart returned empty content")
        if proc.stdin is not None:
            proc.stdin.close()
        try:
            exit_code = proc.wait(timeout=10)
        except subprocess.TimeoutExpired as error:
            raise SmokeError(f"{name} did not exit after stdin close") from error
        if exit_code != 0:
            stderr = proc.stderr.read()[-1000:] if proc.stderr else ""
            raise SmokeError(f"{name} exited with code {exit_code} after stdin close: {stderr}")
        return {
            "url": base,
            "docs": slugs,
            "version": about.get("version"),
            "exit_code": exit_code,
        }
    finally:
        if proc.poll() is None:
            _kill_process_tree(proc.pid, proc, timeout=5.0)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass


def check_external_sidecar(
    sidecar: Path,
    *,
    sandbox: Path,
    env: dict[str, str],
    expected_version: str,
    docs: list[str],
) -> dict[str, Any]:
    if not sidecar.is_file():
        raise SmokeError(f"sidecar binary not found: {sidecar}")
    help_run = _run([str(sidecar), "--help"], cwd=sandbox, env=env, timeout=60)
    if help_run.returncode != 0:
        raise SmokeError(f"sidecar --help failed (exit {help_run.returncode})")
    docs_run = _run([str(sidecar), "help-docs", "--json"], cwd=sandbox, env=env, timeout=60)
    if docs_run.returncode != 0:
        raise SmokeError(f"sidecar help-docs --json failed (exit {docs_run.returncode})")
    try:
        index = json.loads(docs_run.stdout)
    except ValueError as error:
        raise SmokeError("sidecar help-docs --json returned invalid JSON") from error
    slugs = sorted(
        doc["slug"]
        for section in index.get("sections", [])
        for doc in section.get("docs", [])
    )
    if slugs != docs:
        raise SmokeError(f"sidecar Help docs differ from source docs: {slugs} != {docs}")
    about = index.get("about") or {}
    if about.get("version") != expected_version:
        raise SmokeError(
            f"sidecar version {about.get('version')!r} != expected {expected_version!r}"
        )
    headless = check_headless_sidecar(
        [str(sidecar)],
        sandbox=sandbox,
        env=env,
        expected_version=expected_version,
        docs=docs,
        name="external-sidecar",
    )
    return {"path": str(sidecar.resolve()), "docs": slugs, "version": about.get("version"), **headless}


def _is_pe_file(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            dos = handle.read(64)
            if len(dos) < 64 or dos[:2] != b"MZ":
                return False
            pe_offset = struct.unpack_from("<I", dos, 0x3C)[0]
            handle.seek(pe_offset)
            signature = handle.read(4)
            return signature == b"PE\x00\x00"
    except OSError:
        return False


def inspect_installer(path: Path, expected_version: str) -> dict[str, Any]:
    info: dict[str, Any] = {
        "path": str(path),
        "expected_version": expected_version,
        "exists": path.is_file(),
        "ok": False,
    }
    if not info["exists"]:
        info.update(status="missing", error="installer file does not exist")
        return info
    match = _INSTALLER_RE.match(path.name)
    filename_version = match.group("version") if match else None
    pe = _is_pe_file(path)
    size = path.stat().st_size
    info.update(
        size=size,
        pe_header=pe,
        filename_version=filename_version,
        version_matches=filename_version == expected_version,
    )
    if not pe:
        info.update(status="invalid_pe", error="file is not a PE executable")
    elif not match:
        info.update(
            status="invalid_name",
            error="filename does not match 'Local AI Coding Harness_<version>_x64-setup.exe'",
        )
    elif filename_version != expected_version:
        info.update(
            status="stale_version",
            error=f"installer version {filename_version} != repo version {expected_version}",
        )
    elif size < 1024:
        info.update(status="too_small", error="installer file is unexpectedly small")
    else:
        info.update(status="metadata_ok")
    info["ok"] = info["status"] == "metadata_ok"
    return info


def discover_installer(repo: Path) -> Path | None:
    folder = repo / "src-tauri" / "target" / "release" / "bundle" / "nsis"
    if not folder.is_dir():
        return None
    candidates = [path for path in folder.glob("*.exe") if path.is_file()]
    if not candidates:
        return None
    return max(candidates, key=lambda path: path.stat().st_mtime)


def check_installer(
    repo: Path,
    expected_version: str,
    explicit_path: Path | None,
    *,
    require: bool = False,
) -> dict[str, Any]:
    instruction = (
        "On a clean Windows VM/CI runner: build the current installer with "
        "`npm run tauri -- build --bundles nsis`, then inspect it with "
        "`python dev/tools/smoke_wheel.py --installer "
        "\"src-tauri/target/release/bundle/nsis/Local AI Coding Harness_"
        f"{expected_version}_x64-setup.exe\" --require-installer`. "
        "For the actual installer smoke: install silently with the NSIS `/S` flag "
        "(optionally add `/D=<temp-install-dir>` as the last argument), launch the installed "
        "app/sidecar (confirm the exact install path on the VM; Tauri defaults to a per-user "
        "LocalAppData install directory), run `local-agent-sidecar help-docs --json` and "
        "`local-agent-sidecar desktop --headless --port 0 --exit-on-stdin-close --workspace "
        "<dir>` (wait for the readiness JSON, close stdin to stop), check `/api/help`, then "
        "uninstall and clean up the VM. This script intentionally does not run silent install "
        "locally because it writes Start Menu shortcuts and registry keys."
    )
    path = explicit_path if explicit_path is not None else discover_installer(repo)
    if path is None:
        return {
            "status": "failed" if require else "skipped",
            "detail": (
                "no built NSIS installer found (--require-installer)"
                if require
                else "no built NSIS installer found; installer run skipped"
            ),
            "instruction": instruction,
            "data": {"path": None, "required": require},
        }
    info = inspect_installer(path, expected_version)
    if (explicit_path is not None or require) and not info["ok"]:
        return {
            "status": "failed",
            "detail": f"installer check failed ({info.get('status')}): {info.get('error')}",
            "instruction": instruction,
            "data": {**info, "required": require},
        }
    if info["ok"]:
        return {
            "status": "skipped",
            "detail": (
                f"{'required ' if require else ''}installer metadata OK "
                f"({info['size']} bytes, version {expected_version}); "
                "silent install/launch skipped by design"
            ),
            "instruction": instruction,
            "data": {**info, "required": require},
        }
    return {
        "status": "skipped",
        "detail": (
            f"discovered installer {path.name} is not usable for {expected_version} "
            f"({info['status']}: {info.get('error')})"
        ),
        "instruction": instruction,
        "data": {**info, "required": require},
    }


def run_smoke(
    repo: Path,
    *,
    installer: Path | None = None,
    sidecar: Path | None = None,
    require_installer: bool = False,
    wheel: Path | None = None,
) -> dict[str, Any]:
    repo = repo.resolve()
    checks: list[dict[str, Any]] = []
    report: dict[str, Any] = {
        "ok": False,
        "repo": str(repo),
        "python": sys.version.split()[0],
        "require_installer": bool(require_installer),
        "wheel_source": "provided" if wheel is not None else None,
        "checks": checks,
    }

    def record(name: str, status: str, detail: str, data: Any = None) -> None:
        checks.append({"name": name, "status": status, "detail": detail, "data": data})

    try:
        version = repo_version(repo)
        docs = expected_docs(repo)
    except (OSError, SmokeError) as error:
        record("setup", "failed", str(error))
        return report
    report["version"] = version
    report["expected_docs"] = docs

    with tempfile.TemporaryDirectory(prefix="lca-wheel-smoke-") as temp_name:
        workdir = Path(temp_name)
        home = workdir / "home"
        sandbox = workdir / "sandbox"
        sandbox.mkdir()
        env = _sandbox_env(home)

        if wheel is not None:
            provided = Path(wheel).expanduser().resolve()
            report["wheel_source"] = "provided"
            if not provided.is_file():
                record("wheel_build", "failed", f"provided wheel does not exist: {provided}")
                return report
            if provided.suffix.lower() != ".whl":
                record("wheel_build", "failed", f"provided path is not a .whl file: {provided}")
                return report
            try:
                wheel_info = inspect_wheel(provided, repo, version)
            except SmokeError as error:
                record("wheel_build", "failed", f"provided wheel failed inspection: {error}")
                return report
            wheel_path = provided
            report["wheel"] = wheel_info
            record(
                "wheel_build",
                "ok",
                f"provided wheel {wheel_info['name']} ({wheel_info['size']} bytes): "
                f"desktop assets and {len(wheel_info['docs'])} Help docs present",
                {**wheel_info, "source": "provided"},
            )
        else:
            try:
                wheel_path = build_wheel(repo, workdir / "build", env)
                wheel_info = inspect_wheel(wheel_path, repo, version)
            except SmokeError as error:
                record("wheel_build", "failed", str(error))
                return report
            report["wheel_source"] = "built"
            report["wheel"] = wheel_info
            record(
                "wheel_build",
                "ok",
                f"built wheel {wheel_info['name']} ({wheel_info['size']} bytes): "
                f"desktop assets and {len(wheel_info['docs'])} Help docs present",
                {**wheel_info, "source": "built"},
            )

        try:
            venv_dir = workdir / "venv"
            venv_python = create_venv(venv_dir, sandbox, env)
            installed = install_wheel(venv_python, wheel_path, repo, sandbox, env)
            if installed["version"] != version:
                raise SmokeError(
                    f"installed version {installed['version']!r} != expected {version!r}"
                )
        except SmokeError as error:
            record("venv_install", "failed", str(error))
            return report
        report["venv"] = installed
        record(
            "venv_install",
            "ok",
            f"wheel installed into isolated venv; import resolves to {installed['module_file']}",
            installed,
        )

        cli = _venv_script(venv_dir, "local-agent")
        try:
            cli_info = check_cli(
                cli,
                sandbox=sandbox,
                env=env,
                expected_version=version,
                docs=docs,
            )
        except SmokeError as error:
            record("cli", "failed", str(error))
            return report
        report["cli"] = cli_info
        record(
            "cli",
            "ok",
            f"local-agent --help + help-docs --json worked; version {cli_info['version']}, {len(cli_info['docs'])} docs",
            cli_info,
        )

        try:
            mcp_info = check_mcp(
                venv_python,
                sandbox=sandbox,
                home=home,
                env=env,
                purelib=installed["purelib"],
            )
        except SmokeError as error:
            record("mcp", "failed", str(error))
            return report
        report["mcp"] = mcp_info
        record(
            "mcp",
            "ok",
            f"installed serve-mcp handshake OK; tools={', '.join(mcp_info['tools'])}",
            mcp_info,
        )

        try:
            sidecar_info = check_headless_sidecar(
                [str(venv_python), "-m", "local_coding_agent"],
                sandbox=sandbox,
                env=env,
                expected_version=version,
                docs=docs,
                name="wheel-sidecar",
            )
        except SmokeError as error:
            record("sidecar_help", "failed", str(error))
            return report
        report["sidecar"] = sidecar_info
        record(
            "sidecar_help",
            "ok",
            f"installed desktop headless sidecar ready; /api/help served {len(sidecar_info['docs'])} docs",
            sidecar_info,
        )

        if sidecar is not None:
            try:
                external = check_external_sidecar(
                    sidecar,
                    sandbox=sandbox,
                    env=env,
                    expected_version=version,
                    docs=docs,
                )
            except SmokeError as error:
                record("external_sidecar", "failed", str(error))
                report["ok"] = False
                return report
            report["external_sidecar"] = external
            record("external_sidecar", "ok", f"frozen sidecar passed CLI/Help checks: {sidecar}", external)

        try:
            installer_result = check_installer(
                repo, version, installer, require=require_installer
            )
        except Exception as error:  # artifact boundary: surface, never hide
            record("installer", "failed", f"installer inspection crashed: {error}")
            report["ok"] = False
            return report
        report["installer"] = installer_result["data"]
        record(
            "installer",
            installer_result["status"],
            installer_result["detail"],
            {**installer_result["data"], "instruction": installer_result.get("instruction")},
        )

    report["ok"] = bool(checks) and all(check["status"] in ("ok", "skipped") for check in checks)
    return report


def format_summary(report: dict[str, Any]) -> str:
    lines = [
        f"Repo: {report.get('repo')}  Version: {report.get('version', '?')}  Python: {report.get('python')}"
    ]
    if report.get("require_installer"):
        lines.append("Installer gate: required (--require-installer)")
    if report.get("wheel"):
        wheel = report["wheel"]
        source = report.get("wheel_source") or "built"
        lines.append(
            f"Wheel ({source}): {wheel['name']}  sha256={wheel['sha256']}"
        )
    for check in report.get("checks", []):
        label = {"ok": "ok", "skipped": "skip", "failed": "fail"}.get(
            check.get("status"), str(check.get("status"))
        )
        lines.append(f"[{label}] {check.get('name')}: {check.get('detail')}")
        if check.get("status") in ("skipped", "failed"):
            instruction = (check.get("data") or {}).get("instruction")
            if instruction:
                lines.append(f"       instruction: {instruction}")
    lines.append("SMOKE OK" if report.get("ok") else "SMOKE FAILED")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo",
        type=Path,
        default=DEFAULT_REPO,
        help="Repository root containing pyproject.toml (default: current repository)",
    )
    parser.add_argument(
        "--installer",
        type=Path,
        default=None,
        help="Explicit Windows NSIS installer to inspect (version must match pyproject)",
    )
    parser.add_argument(
        "--sidecar",
        type=Path,
        default=None,
        help="Optional frozen sidecar executable to check in addition to the wheel",
    )
    parser.add_argument(
        "--require-installer",
        action="store_true",
        help=(
            "Strict release gate: fail if no NSIS installer is discovered or its "
            "PE/name/version metadata does not match pyproject.toml"
        ),
    )
    parser.add_argument(
        "--wheel",
        type=Path,
        default=None,
        help="Use an already built .whl instead of building one from the source tree",
    )
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    args = parser.parse_args(argv)
    if not (args.repo / "pyproject.toml").is_file():
        print(f"smoke_wheel: not a repository root: {args.repo}", file=sys.stderr)
        return 2
    try:
        report = run_smoke(
            args.repo,
            installer=args.installer,
            sidecar=args.sidecar,
            require_installer=args.require_installer,
            wheel=args.wheel,
        )
    except Exception as error:  # report any unexpected smoke-boundary failure
        report = {
            "ok": False,
            "repo": str(args.repo),
            "checks": [
                {
                    "name": "unexpected",
                    "status": "failed",
                    "detail": f"{type(error).__name__}: {error}",
                    "data": None,
                }
            ],
        }
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_summary(report))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
