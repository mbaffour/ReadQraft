"""RQ-8 / RQ-23: one entry point per tool, and no cwd-relative PATH."""
from __future__ import annotations

import os
import sys
from pathlib import Path

from app import config
from app.models.schemas import DetectedSample, RunOptions, SampleStatus
from app.pipeline.commands import cutadapt_command, multiqc_command
from app.services import tools as tools_module

PAIRED = DetectedSample(sample_id="S1", r1_file="S1_R1.fastq.gz", r2_file="S1_R2.fastq.gz", status=SampleStatus.paired)


def test_python_executable_is_never_the_bare_name(monkeypatch):
    monkeypatch.delenv("READQRAFT_PYTHON", raising=False)
    assert config.python_executable() == sys.executable
    assert Path(config.python_executable()).is_absolute()


def test_python_executable_can_be_overridden(monkeypatch):
    monkeypatch.setenv("READQRAFT_PYTHON", "/opt/py/bin/python3")
    assert config.python_executable() == "/opt/py/bin/python3"


def test_module_fallback_uses_the_resolved_interpreter(monkeypatch):
    monkeypatch.setattr(tools_module.shutil, "which", lambda *a, **k: None)
    monkeypatch.delenv("READQRAFT_PYTHON", raising=False)
    assert tools_module.tool_invocations("multiqc") == [[sys.executable, "-m", "multiqc"]]
    assert tools_module.tool_invocations("fastqc") == []


def test_probe_and_run_share_the_same_entry_point(monkeypatch):
    """The multiqc argv used for --version is the argv used for the real run."""
    monkeypatch.setattr(tools_module.shutil, "which", lambda name, **k: f"/env/bin/{name}")
    invocation = tools_module.tool_invocations("multiqc")[0]
    assert invocation == ["/env/bin/multiqc"]
    assert multiqc_command(Path("/p"), invocation)[0] == invocation[0]

    cut = tools_module.tool_invocations("cutadapt")[0]
    assert cutadapt_command(PAIRED, Path("/p"), RunOptions(), cut)[0] == cut[0]


def test_tool_search_path_ignores_the_working_directory(monkeypatch, tmp_path):
    """A .tools/readqraft-bio/bin in the cwd must never be picked up (RQ-23)."""
    bogus = tmp_path / ".tools" / "readqraft-bio" / "bin"
    bogus.mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("READQRAFT_TOOL_ENV", raising=False)
    assert str(bogus.resolve()) not in config.tool_search_path().split(os.pathsep)


def test_tool_environment_does_not_mutate_the_process(monkeypatch, tmp_path):
    env_dir = tmp_path / "readqraft-bio"
    (env_dir / "bin").mkdir(parents=True)
    monkeypatch.setenv("READQRAFT_TOOL_ENV", str(env_dir))
    before = os.environ["PATH"]
    env = config.tool_environment()
    assert env["PATH"].startswith(str((env_dir / "bin").resolve()))
    assert os.environ["PATH"] == before
