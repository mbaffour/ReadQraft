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
