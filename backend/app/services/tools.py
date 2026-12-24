from __future__ import annotations

import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor

from app.config import mock_tools_enabled, python_executable, tool_environment, tool_search_path
from app.models.schemas import ToolStatus

TOOL_VERSION_ARGS = {
    "fastqc": ["--version"],
    "fastp": ["--version"],
    "multiqc": ["--version"],
    "cutadapt": ["--version"],
}

# Tools that are also importable Python modules, used only as a fallback when no
# console script is on PATH.
MODULE_FALLBACKS = {"multiqc", "cutadapt"}

CORE_REQUIRED_TOOLS = {"fastqc", "multiqc"}
TRIMMING_TOOLS = {"fastp", "cutadapt"}

INSTALL_HINT = (
    "Install it with the bundled tool environment (npm run tools:install) "
    "or with conda: conda install -c conda-forge -c bioconda <tool>."
)


def tool_invocations(name: str) -> list[list[str]]:
    """Candidate argv prefixes for a tool, most preferred first.

    check_tool() probes these and records the one that worked, and the pipeline
    runs that same prefix - so a tool can never be probed one way and executed
    another (RQ-8).
    """
    candidates: list[list[str]] = []
    path = shutil.which(name, path=tool_search_path())
    if path:
        candidates.append([path])
    if name in MODULE_FALLBACKS:
        candidates.append([python_executable(), "-m", name])
    return candidates


def check_tool(name: str) -> ToolStatus:
    """Probe a single tool. The ``required`` flag is applied by ``check_tools``."""
    env = tool_environment()
    version_args = TOOL_VERSION_ARGS[name]
    last_message: str | None = None
    for invocation in tool_invocations(name):
        try:
            proc = subprocess.run([*invocation, *version_args], capture_output=True, text=True, timeout=30, check=False, env=env)
        except Exception as exc:  # pragma: no cover - defensive only
            last_message = f"Version check failed: {exc}"
            continue
        output = (proc.stdout or proc.stderr).strip()
        if proc.returncode != 0:
            last_message = f"Found {invocation[0]}, but the version check failed: {output.splitlines()[0] if output else 'no output'}"
            continue
        return ToolStatus(
            name=name,
            available=True,
            version=output.splitlines()[0] if output else None,
            path=invocation[0],
            invocation=invocation,
            required=False,
        )
    return ToolStatus(name=name, available=False, required=False, message=last_message)


def _apply_requirements(items: list[ToolStatus]) -> list[ToolStatus]:
    by_name = {tool.name: tool for tool in items}
    for tool in items:
        tool.required = False
    for name in CORE_REQUIRED_TOOLS:
        by_name[name].required = True
    if by_name["fastp"].available:
        by_name["fastp"].required = True
    elif by_name["cutadapt"].available:
        by_name["cutadapt"].required = True
    else:
        # Neither trimmer is present: both are listed as required so the user
        # can see that at least one of them has to be installed.
        by_name["fastp"].required = True
        by_name["cutadapt"].required = True

    for tool in items:
        if tool.available or tool.message:
            continue
        if tool.required:
            tool.message = f"Missing required tool. {INSTALL_HINT}"
            if mock_tools_enabled():
                tool.message += " Development mock mode is enabled, so runs will produce clearly-marked mock output."
        else:
            tool.message = "Optional tool not found."
    return items


def check_tools() -> list[ToolStatus]:
    # Each probe starts a program (FastQC a JVM), so they are run side by side.
    with ThreadPoolExecutor(max_workers=len(TOOL_VERSION_ARGS)) as pool:
        return _apply_requirements(list(pool.map(check_tool, TOOL_VERSION_ARGS)))


def tools_by_name() -> dict[str, ToolStatus]:
    return {tool.name: tool for tool in check_tools()}


def missing_required_tools(tools: dict[str, ToolStatus]) -> list[str]:
    """Names of tools that must be present before a real analysis can run."""
    missing = [name for name in sorted(CORE_REQUIRED_TOOLS) if not tools[name].available]
    if not any(tools[name].available for name in TRIMMING_TOOLS):
        missing.append("fastp or cutadapt")
    return missing
