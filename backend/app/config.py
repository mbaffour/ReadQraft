from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

from app import __version__


APP_NAME = "ReadQraft"
# The one version number: backend/app/__init__.py. tests/test_version.py checks the others.
APP_VERSION = __version__
HOST = "127.0.0.1"


def data_root() -> Path:
    configured = os.environ.get("READQRAFT_DATA_DIR")
    if configured:
        return Path(configured).expanduser().resolve()
    return (Path.home() / ".readqraft" / "projects").resolve()


def mock_tools_enabled() -> bool:
    # Default off so mock QC results are never produced silently. Set
    # READQRAFT_ALLOW_MOCK_TOOLS=1 explicitly to enable development mock mode.
    return os.environ.get("READQRAFT_ALLOW_MOCK_TOOLS", "0") == "1"


def api_token() -> str | None:
    """Shared secret required on every /api route when it is set."""
    token = os.environ.get("READQRAFT_API_TOKEN", "").strip()
    return token or None


def _tool_env_candidates() -> list[Path]:
    """Tool environments, in priority order.

    Deliberately never derived from Path.cwd(): in the packaged app the working
    directory is whatever the OS hands Electron, so a cwd-relative lookup would
    let anyone who can write ./.tools/readqraft-bio/bin get code executed by
    ReadQraft (RQ-23).
    """
    candidates: list[Path] = []
    configured = os.environ.get("READQRAFT_TOOL_ENV")
    if configured:
        candidates.append(Path(configured).expanduser())
    if getattr(sys, "frozen", False):
        # PyInstaller sidecar: look next to the executable.
        exe_dir = Path(sys.executable).resolve().parent
        candidates.extend([exe_dir / "readqraft-bio", exe_dir.parent / "tools" / "readqraft-bio"])
    # Source checkout: <repo>/.tools/readqraft-bio, resolved from this file.
    repo_root = Path(__file__).resolve().parents[2]
    candidates.append(repo_root / ".tools" / "readqraft-bio")
    return candidates


def tool_environment_dir() -> Path | None:
    for env_dir in _tool_env_candidates():
        if (env_dir / "bin").exists() or (env_dir / "Scripts").exists():
            return env_dir
    return None


def tool_search_path() -> str:
    """PATH to use when looking for and running bioinformatics tools."""
    current = os.environ.get("PATH", os.defpath)
    env_dir = tool_environment_dir()
    if not env_dir:
        return current
    extra = [env_dir / "bin", env_dir / "Scripts", env_dir / "Library" / "bin"]
    prefix = [str(path.resolve()) for path in extra if path.exists()]
    parts = [part for part in current.split(os.pathsep) if part]
    return os.pathsep.join([*prefix, *[part for part in parts if part not in prefix]])


def tool_environment() -> dict[str, str]:
    """Environment for tool subprocesses.

    Returned as an explicit env rather than mutated into os.environ, so a tool
    lookup can never change the whole server process's PATH.
    """
    env = dict(os.environ)
    env["PATH"] = tool_search_path()
    env_dir = tool_environment_dir()
    if env_dir:
        java_home = env_dir / "lib" / "jvm"
        if java_home.exists() and not env.get("JAVA_HOME"):
            env["JAVA_HOME"] = str(java_home.resolve())
    return env


def python_executable() -> str:
    """The interpreter used for `python -m <tool>` fallbacks.

    Never the bare name "python", which does not exist on a stock macOS and may
    resolve to an unrelated interpreter elsewhere (RQ-8).
    """
    configured = os.environ.get("READQRAFT_PYTHON")
    if configured:
        return configured
    if getattr(sys, "frozen", False):
        # sys.executable is the PyInstaller sidecar, not a usable interpreter.
        path = tool_search_path()
        return shutil.which("python3", path=path) or shutil.which("python", path=path) or sys.executable
    return sys.executable
