from __future__ import annotations

import shutil
import subprocess

from app.config import apply_tool_environment, mock_tools_enabled
from app.models.schemas import ToolStatus

TOOL_VERSION_ARGS = {
    "fastqc": ["--version"],
    "fastp": ["--version"],
    "multiqc": ["--version"],
    "cutadapt": ["--version"],
}

CORE_REQUIRED_TOOLS = {"fastqc", "multiqc"}
TRIMMING_TOOLS = {"fastp", "cutadapt"}

INSTALL_HINT = (
    "Install it with the bundled tool environment (npm run tools:install) "
    "or with conda: conda install -c conda-forge -c bioconda <tool>."
)


def check_tool(name: str) -> ToolStatus:
    """Probe a single tool. The ``required`` flag is applied by ``check_tools``."""
    apply_tool_environment()
    path = shutil.which(name)
    if not path:
        return ToolStatus(name=name, available=False, required=False)
    try:
        proc = subprocess.run([path, *TOOL_VERSION_ARGS[name]], capture_output=True, text=True, timeout=10, check=False)
        output = (proc.stdout or proc.stderr).strip()
        if proc.returncode != 0:
            return ToolStatus(
                name=name,
                available=False,
                path=path,
                required=False,
                message=f"Found executable, but version check failed: {output.splitlines()[0] if output else 'no output'}",
            )
        version = output.splitlines()[0] if output else None
    except Exception as exc:  # pragma: no cover - defensive only
        return ToolStatus(name=name, available=True, path=path, required=False, message=f"Version check failed: {exc}")
    return ToolStatus(name=name, available=True, version=version, path=path, required=False)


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
    return _apply_requirements([check_tool(name) for name in TOOL_VERSION_ARGS])


def tools_by_name() -> dict[str, ToolStatus]:
    return {tool.name: tool for tool in check_tools()}


def missing_required_tools(tools: dict[str, ToolStatus]) -> list[str]:
    """Names of tools that must be present before a real analysis can run."""
    missing = [name for name in sorted(CORE_REQUIRED_TOOLS) if not tools[name].available]
    if not any(tools[name].available for name in TRIMMING_TOOLS):
        missing.append("fastp or cutadapt")
    return missing
