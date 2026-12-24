import pytest

from app.models.schemas import SampleStatus
from app.services.samples import detect_samples


def test_detect_paired_end_r1_r2():
    samples = detect_samples(["Tumor_R1.fastq.gz", "Tumor_R2.fastq.gz"])
    assert len(samples) == 1
    assert samples[0].sample_id == "Tumor"
    assert samples[0].status == SampleStatus.paired


def test_detect_single_end():
    samples = detect_samples(["SampleA.fastq.gz"])
    assert samples[0].status == SampleStatus.single


def test_missing_pair_flagged():
    samples = detect_samples(["SampleA_R1.fastq.gz"])
    assert samples[0].status == SampleStatus.incomplete
    assert samples[0].warnings


# RQ-9: a bare digit in the middle of a name is not a mate marker.
def test_single_end_name_with_a_dash_one_is_not_a_pair():
    samples = detect_samples(["run-1_reads.fastq.gz"])
    assert len(samples) == 1
    assert samples[0].status == SampleStatus.single
    assert samples[0].sample_id == "run-1_reads"
    assert samples[0].r1_file == "run-1_reads.fastq.gz"


def test_sra_style_underscore_pairs_still_pair():
    samples = detect_samples(["Rep_1.fastq.gz", "Rep_2.fastq.gz"])
    assert len(samples) == 1
    assert samples[0].sample_id == "Rep"
    assert samples[0].status == SampleStatus.paired


# RQ-25: bcl2fastq names must not be mangled.
def test_bcl2fastq_names():
    samples = detect_samples(["SampleA_L001_R1_001.fastq.gz", "SampleA_L001_R2_001.fastq.gz"])
    assert len(samples) == 1
    assert samples[0].sample_id == "SampleA_L001"
    assert samples[0].status == SampleStatus.paired


def test_bcl2fastq_lanes_stay_separate():
    samples = detect_samples(
        [
            "SampleA_L001_R1_001.fastq.gz",
            "SampleA_L001_R2_001.fastq.gz",
            "SampleA_L002_R1_001.fastq.gz",
            "SampleA_L002_R2_001.fastq.gz",
        ]
    )
    assert sorted(sample.sample_id for sample in samples) == ["SampleA_L001", "SampleA_L002"]
    assert all(sample.status == SampleStatus.paired and not sample.warnings for sample in samples)


def test_dot_and_dash_mate_markers():
    assert detect_samples(["Tumor.R1.fastq.gz", "Tumor.R2.fastq.gz"])[0].sample_id == "Tumor"
    assert detect_samples(["Tumor-R1.fq", "Tumor-R2.fq"])[0].status == SampleStatus.paired


def test_forward_reverse_words():
    samples = detect_samples(["phageP1_forward.fastq.gz", "phageP1_reverse.fastq.gz"])
    assert len(samples) == 1
    assert samples[0].status == SampleStatus.paired


def test_missing_pair_message_offers_a_way_out():
    samples = detect_samples(["SampleA_R1.fastq.gz"])
    assert samples[0].status == SampleStatus.incomplete
    assert "skipped" in samples[0].warnings[0]


# REA-R1-02 / REA-R1-03: what each set of names must become, as
# (sample id, R1 or single file, R2 file, status).
P, S, M = "paired-end", "single-end", "missing-pair"
CASES = {
    "three single-end isolates": (
        ["Phage_001.fastq.gz", "Phage_002.fastq.gz", "Phage_003.fastq.gz"],
        [("Phage_001", "Phage_001.fastq.gz", None, S), ("Phage_002", "Phage_002.fastq.gz", None, S), ("Phage_003", "Phage_003.fastq.gz", None, S)],
    ),
    "two numbered paired isolates": (
        [f"Phage_{i}_R{m}.fastq.gz" for i in (101, 102) for m in (1, 2)],
        [("Phage_101", "Phage_101_R1.fastq.gz", "Phage_101_R2.fastq.gz", P), ("Phage_102", "Phage_102_R1.fastq.gz", "Phage_102_R2.fastq.gz", P)],
    ),
    "replicates named R1 and R2": (
        [f"WT_R{r}_R{m}.fastq.gz" for r in (1, 2) for m in (1, 2)],
        [("WT_R1", "WT_R1_R1.fastq.gz", "WT_R1_R2.fastq.gz", P), ("WT_R2", "WT_R2_R1.fastq.gz", "WT_R2_R2.fastq.gz", P)],
    ),
    "replicates named R1 and R2, bcl2fastq": (
        [f"WT_R{r}_S{r}_L001_R{m}_001.fastq.gz" for r in (1, 2) for m in (1, 2)],
        [
            ("WT_R1_S1_L001", "WT_R1_S1_L001_R1_001.fastq.gz", "WT_R1_S1_L001_R2_001.fastq.gz", P),
            ("WT_R2_S2_L001", "WT_R2_S2_L001_R1_001.fastq.gz", "WT_R2_S2_L001_R2_001.fastq.gz", P),
        ],
    ),
    "explicit marker beats a bare digit": (
        ["Sample_R1_rep_2.fastq.gz", "Sample_R2_rep_2.fastq.gz"],
        [("Sample_rep_2", "Sample_R1_rep_2.fastq.gz", "Sample_R2_rep_2.fastq.gz", P)],
    ),
    "chunks are separate and never cross-paired": (
        [f"A_S1_L001_R{m}_{c}.fastq.gz" for c in ("001", "002") for m in (1, 2)],
        [
            ("A_S1_L001_001", "A_S1_L001_R1_001.fastq.gz", "A_S1_L001_R2_001.fastq.gz", P),
            ("A_S1_L001_002", "A_S1_L001_R1_002.fastq.gz", "A_S1_L001_R2_002.fastq.gz", P),
        ],
    ),
    "uneven chunks": (
        ["A_R1_001.fastq.gz", "A_R1_002.fastq.gz", "A_R2_001.fastq.gz"],
        [("A_001", "A_R1_001.fastq.gz", "A_R2_001.fastq.gz", P), ("A_002", "A_R1_002.fastq.gz", None, M)],
    ),
    "mismatched chunks are not mates": (
        ["A_R1_001.fastq.gz", "A_R2_002.fastq.gz"],
        [("A_001", "A_R1_001.fastq.gz", None, M), ("A_002", None, "A_R2_002.fastq.gz", M)],
    ),
    "one stem, two extensions": (
        ["reads.fastq.gz", "reads.fq"],
        [("reads", "reads.fastq.gz", None, S), ("reads_fq", "reads.fq", None, S)],
    ),
    "single-end file next to a marked one": (
        ["reads.fastq.gz", "reads_1.fastq.gz", "reads_2.fastq.gz"],
        [("reads", "reads.fastq.gz", None, S), ("reads_set2", "reads_1.fastq.gz", "reads_2.fastq.gz", P)],
    ),
    "two styles of the same name": (
        ["A.R1.fastq.gz", "A.R2.fastq.gz", "A_R1.fastq.gz", "A_R2.fastq.gz"],
        [("A", "A.R1.fastq.gz", "A.R2.fastq.gz", P), ("A_set2", "A_R1.fastq.gz", "A_R2.fastq.gz", P)],
    ),
    "plate and well numbers": (
        ["Plate_1_001.fastq.gz", "Plate_1_002.fastq.gz"],
        [("Plate_1_001", "Plate_1_001.fastq.gz", None, S), ("Plate_1_002", "Plate_1_002.fastq.gz", None, S)],
    ),
    "ids that differ only by case": (
        ["Sample.fastq.gz", "sample.fq"],
        [("Sample", "Sample.fastq.gz", None, S), ("sample_fq", "sample.fq", None, S)],
    ),
}


@pytest.mark.parametrize("name", CASES)
def test_name_cases(name):
    files, expected = CASES[name]
    found = [(s.sample_id, s.r1_file, s.r2_file, s.status.value) for s in detect_samples(files)]
    assert sorted(found, key=str) == sorted(expected, key=str)


@pytest.mark.parametrize("name", CASES)
def test_every_file_is_in_exactly_one_sample_with_its_own_outputs(name):
    files, _ = CASES[name]
    samples = detect_samples(files)
    used = [f for s in samples for f in (s.r1_file, s.r2_file) if f]
    assert sorted(used) == sorted(files)
    outputs = [
        out.casefold()
        for s in samples
        for out in ([f"{s.sample_id}_R1", f"{s.sample_id}_R2"] if s.status == SampleStatus.paired else [s.sample_id])
    ]
    assert len(outputs) == len(set(outputs))


def test_all_names_together_still_keep_every_file():
    files = sorted({f for names, _ in CASES.values() for f in names})
    used = [f for s in detect_samples(files) for f in (s.r1_file, s.r2_file) if f]
    assert sorted(used) == files


def test_a_renamed_library_says_so():
    samples = {s.sample_id: s for s in detect_samples(["reads.fastq.gz", "reads.fq"])}
    assert "kept separate" in samples["reads_fq"].warnings[0]
    assert not samples["reads"].warnings


def test_single_end_output_cannot_overwrite_a_mate_of_another_sample():
    """WT (paired) writes WT_R1; an unpaired sample called WT_R1 must not."""
    files = ["WT_R1.fastq.gz", "WT_R2.fastq.gz", "WT_R1_R1.fastq.gz"]
    ids = {s.sample_id: s.status for s in detect_samples(files)}
    assert ids["WT"] == SampleStatus.paired
    assert "WT_R1" not in ids
