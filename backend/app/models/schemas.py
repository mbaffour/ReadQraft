from __future__ import annotations

import re
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field, field_validator, model_validator

# Only unambiguous DNA bases, plus N, which cutadapt treats as a wildcard and
# fastp refuses (checked once the engine is known, see fastp_adapter_problem).
# Other ambiguity codes such as R/Y/S/W are not accepted at all (RQ-15).
_ADAPTER_PATTERN = re.compile(r"^[ACGTN]+$")
ADAPTER_MIN_LENGTH = 5
ADAPTER_MAX_LENGTH = 100


class ToolStatus(BaseModel):
    name: str
    available: bool
    version: str | None = None
    path: str | None = None
    # The argv prefix that was successfully probed, and that the pipeline reuses
    # verbatim, so a tool is never probed one way and executed another.
    invocation: list[str] = Field(default_factory=list)
    required: bool = True
    message: str | None = None


class HealthResponse(BaseModel):
    app: str = "ReadQraft"
    version: str
    status: str = "ok"


class QualityEncoding(str, Enum):
    auto = "auto"
    phred33 = "phred33"
    phred64 = "phred64"


class SampleStatus(str, Enum):
    paired = "paired-end"
    single = "single-end"
    incomplete = "missing-pair"


class DetectedSample(BaseModel):
    sample_id: str
    r1_file: str | None = None
    r2_file: str | None = None
    status: SampleStatus
    warnings: list[str] = Field(default_factory=list)


class UploadedFileInfo(BaseModel):
    filename: str
    size_bytes: int
    sha256: str


class UploadResponse(BaseModel):
    project_id: str
    files: list[UploadedFileInfo]
    samples: list[DetectedSample]
    warnings: list[str] = Field(default_factory=list)


class RunOptions(BaseModel):
    mode: str = "simple"
    trimming_engine: str = "fastp"
    # A quality *trim* threshold on both engines, but not the same algorithm:
    # fastp cuts from the first sliding window whose mean is below it, cutadapt
    # -q runs a running sum from the 3' end. See docs/user_guide.md. fastp takes only
    # 1 to 30, checked once the engine is known (commands.fastp_quality_problem).
    phred_quality_threshold: int = Field(default=20, ge=0, le=40)
    quality_trim_window: int = Field(default=4, ge=1, le=1000)
    minimum_read_length: int = Field(default=50, ge=1, le=10000)
    adapter_sequence: str | None = None
    # Read 2 adapter for paired-end data. Blank: see commands.adapter_pair.
    adapter_sequence_r2: str | None = None
    auto_detect_adapters: bool = True
    # None = let fastp decide from the instrument signature (recommended).
    poly_g_trimming: bool | None = None
    poly_x_trimming: bool = False
    quality_encoding: QualityEncoding = QualityEncoding.auto
    # Analyse a file whose mate is missing as a single-end library instead of
    # skipping it. bcl2fastq names ordinary single-end files *_R1_001 (REA-R1-19).
    unpaired_as_single_end: bool = False
    threads: int = Field(default=4, ge=1, le=128)
    keep_intermediate_files: bool = True
    generate_methods_text: bool = True
    generate_checksums: bool = True
    checksum_read_files: bool = False

    @field_validator("adapter_sequence", "adapter_sequence_r2")
    @classmethod
    def _validate_adapter_sequence(cls, value: str | None) -> str | None:
        if value is None:
            return None
        # fastp rejects lower-case adapters, so there is one spelling only.
        value = value.strip().upper()
        if not value:
            return None
        if not _ADAPTER_PATTERN.match(value):
            raise ValueError(
                "must contain only A, C, G, T or N. Other IUPAC ambiguity codes would never match."
            )
        if not ADAPTER_MIN_LENGTH <= len(value) <= ADAPTER_MAX_LENGTH:
            raise ValueError(f"must be between {ADAPTER_MIN_LENGTH} and {ADAPTER_MAX_LENGTH} bases long.")
        return value

    @model_validator(mode="after")
    def _r2_adapter_needs_r1(self) -> "RunOptions":
        if self.adapter_sequence_r2 and not self.adapter_sequence:
            raise ValueError("Give the read 1 adapter as well as the read 2 adapter.")
        return self


class RunResponse(BaseModel):
    job_id: str
    project_id: str
    status: str


class JobEvent(BaseModel):
    job_id: str
    status: str
    step: str
    message: str
    progress: int = Field(ge=0, le=100)
    sample_id: str | None = None
    level: str = "info"
    # Tool output behind a failure, shown in the technical log only.
    detail: str | None = None


class JobStatus(BaseModel):
    job_id: str
    project_id: str
    status: str
    progress: int
    current_step: str
    events: list[JobEvent] = Field(default_factory=list)


class ProjectResults(BaseModel):
    project_id: str
    status: str
    # True when the run was a development mock run. The UI must show this
    # prominently; a mock run contains no real analysis.
    mock_mode: bool = False
    samples: list[dict[str, Any]]
    reports: list[dict[str, str]]
    downloads: dict[str, str]
    trimmed_files: list[dict[str, Any]] = Field(default_factory=list)
    project_path: str | None = None
    warnings: list[str] = Field(default_factory=list)
    error: str | None = None
    methods_text: str | None = None
