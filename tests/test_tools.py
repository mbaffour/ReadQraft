"""RQ-21: missing required tools must not be described as optional."""
from app.models.schemas import ToolStatus
from app.services.tools import _apply_requirements, missing_required_tools


def _items(**available):
    return [ToolStatus(name=name, available=available.get(name, False)) for name in ["fastqc", "fastp", "multiqc", "cutadapt"]]


def test_missing_required_tool_is_reported_as_required():
    by_name = {tool.name: tool for tool in _apply_requirements(_items())}
    assert by_name["fastqc"].required is True
    assert "Missing required tool." in by_name["fastqc"].message
    assert "Optional" not in by_name["fastqc"].message


def test_second_trimmer_is_optional_when_one_is_present():
    by_name = {tool.name: tool for tool in _apply_requirements(_items(fastqc=True, multiqc=True, fastp=True))}
    assert by_name["fastp"].required is True
    assert by_name["cutadapt"].required is False
    assert by_name["cutadapt"].message == "Optional tool not found."


def test_missing_required_tools_lists_the_trimmer_choice():
    by_name = {tool.name: tool for tool in _apply_requirements(_items(fastqc=True, multiqc=True))}
    assert missing_required_tools(by_name) == ["fastp or cutadapt"]
    assert missing_required_tools({t.name: t for t in _apply_requirements(_items(fastp=True))}) == ["fastqc", "multiqc"]
