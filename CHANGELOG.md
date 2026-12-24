# Changelog

## 0.3.1 - unreleased

- Numbers change: when a 1/2 or forward/reverse follows an R1/R2 in a file name (`WT_R1_1`, `WT_R1_2`, `WT_R2_1`, `WT_R2_2`), the read names decide which of the two is the mate. The four files above, two paired-end replicates, were paired across the replicates and both were left out; now `WT_R1` and `WT_R2` are analysed (in the test, 0 of 2 samples before, 100 and 200 read pairs now). `WT_R1_1` and `WT_R1_2` alone were two samples with a missing mate, or two single-end samples (`WT_1`, `WT_2`, counted in reads) when that was ticked; they are now one pair, `WT_R1`. Files where R1/R2 is the mate are paired as before.
- If the read names fit both ways, R1/R2 is still taken as the mate, and the sample table and the run now say so.
- If MultiQC fails, the run completes with a warning, and the trimmed reads and separate reports are listed. It ended as a failed run without results. MultiQC is not claimed or cited in the methods text when it made no report.
- The methods text and the workflow summary no longer call Cutadapt at threshold 0 quality trimming. `-q 0` trims nothing.
- The message about a quality threshold that fastp refuses says that Cutadapt is chosen in Advanced Mode.

## 0.3.0 - unreleased

Numbers that change:

- Numbers change: files numbered at the end of the name (`Phage_001`, `Phage_002`, `Phage_003`) are separate samples. They were merged into one sample and all but the last were dropped without a warning. Sample ids keep the number: `Phage` is now `Phage_001`. Chunk files (`_R1_001`, `_R1_002`) are likewise kept apart instead of losing the first.
- Numbers change: when a name holds more than one R1/R2, the last is the mate. `WT_R1_R1` was paired with `WT_R2_R1` (two R1 files of different replicates); it is now paired with `WT_R1_R2`.
- Numbers change: the quality encoding is decided per sample. One phred+64 sample made every sample read as phred+64; in a two-sample test with Cutadapt the phred+33 sample went from 0 of 5,000 pairs kept to 5,000 of 5,000.
- Numbers change: results are read only from the engine that ran. A Cutadapt run after a fastp run in the same project showed the fastp counts.
- Numbers change: paired-end samples are counted in read pairs with both engines. fastp counts were reads (R1 + R2), so they are halved: 10,000 to 5,000 for a 5,000-pair library. The percentage kept is the same. The table names the unit.
- Numbers change: Cutadapt removes Nextera / Illumina DNA Prep adapters as well as TruSeq by default. In a synthetic 5,000-pair Nextera library, reads with 5 or more adapter bases left went from 903 (R1) and 945 (R2) to 0. In a TruSeq library the extra sequence also trims chance matches of about 3 bases: 148 of 10,000 reads changed and 0.04 % of bases were lost.
- Numbers change: a TruSeq read 1 adapter typed for paired-end Cutadapt or fastp data is paired with the TruSeq read 2 adapter. It was used for both mates; with Cutadapt that left 5 or more adapter bases in 780 of 5,000 read 2 reads, now 0. (The fastp effect was not measured.) There is a new box for the read 2 adapter.
- Numbers change: turning "auto detect adapters" off turns adapter trimming off in fastp (`--disable_adapter_trimming`). It had no effect before.

Fixed:

- fastp refuses a quality threshold outside 1 to 30. The form and the run now say so before anything starts; 0 and 31 to 40 were accepted, failed every sample, and a rerun lost the earlier results. Cutadapt still takes 0 to 40.
- The packaged desktop app no longer opens a blank window.
- The two files of a pair must have matching read names and read counts; otherwise the sample is left out with a reason.
- One empty, damaged or mismatched file leaves out its own sample only.
- A rerun starts from clean output folders and never reports files of an earlier run. A run that is refused before it starts leaves earlier results alone. A project cannot be changed while it is running.
- The methods text describes every kind of sample in the run, uses single-end wording for single-end reads, names the samples left out, and does not claim a MultiQC report that was not made.
- Files whose names differ only by capital letters no longer overwrite each other. A renamed duplicate gets `_copy2`, which cannot be read as a mate, and both mates get the same new name.
- Adding R1 and then R2 gives one pair. New analysis starts a new project. Files without a mate can be run as single-end.
- Trimmed files are listed with download links and the project folder is shown (with Show in folder in the desktop app). FastQC reports are in the ZIP.
- Downloads and reports no longer replace the app, and a reload keeps the current project.
- Upload progress, per-sample progress, field messages for invalid settings, one message area, a progress bar that stops where a cancelled run stopped, and no sideways scrolling on a phone-sized window.
- Simple Mode names settings it does not show; settings that Cutadapt ignores are disabled and reported.
- Failed and cancelled runs keep their command log. `commands.txt` can be pasted when a path has spaces. `checksums.tsv` includes the raw-file hashes.
- Quitting the app stops a running tool and everything it started. The API token is not written to the log.
- FastQC reads all files in one command, tools are looked up in parallel and off the event loop, and uploads are hashed while they are copied.
- Preset "Adapter-focused cleanup" is now called "Light quality trimming", which is what it does.

## 0.2.0 - 2026-09-12 (never released as a build)

The September 2026 audit; every item is in `AUDIT-2026-09.md`.

- Numbers change: fastp quality-trims (`--cut_right`); before, the quality setting only filtered reads.
- Numbers change: Cutadapt removes TruSeq adapters by default, and poly-G trimming is automatic instead of always on.
- A missing tool fails the run; mock output is only made on request and is marked everywhere.
- The methods text is written from the command that ran, with citations. `CITATION.cff` added.
- FASTQ files are validated, phred+64 is detected, bcl2fastq names are read correctly, and unpaired files are skipped instead of blocking the run.
- Cancel stops the tool. The local API needs a token made at each launch. Tool downloads are pinned and verified, and the tests run in CI.

## 0.1.0

- Initial MVP scaffold for ReadQraft.
- Electron + React frontend.
- FastAPI local backend.
- FASTQ upload, sample detection, pipeline command construction, progress events, results, and reproducibility ZIP generation.
