# ReadQraft User Guide

## Selecting FASTQ Files

Use the file picker or drag-and-drop FASTQ files [raw sequencing read files]. **Choose files** adds to the current analysis; **New analysis** starts a separate project and keeps the old one on disk.

Paired-end files are recognised by `_R1/_R2`, `.R1/.R2`, `-R1/-R2`, `forward/reverse`, or `_1/_2` at the end of the name. The last R1/R2 in a name is the mate, so replicates may be called R1 and R2 as well. If a 1/2 or forward/reverse follows an R1/R2 (`WT_R1_2`), the read names in the files decide which of the two is the mate. Every file appears once in the sample table. A number at the end of a name that is not a mate (`Phage_001`) stays part of the sample name, and lanes and chunks are not merged.

A file whose mate is missing is skipped, unless you tick **Analyse files without a mate as single-end**.

Before anything runs, ReadQraft reads the first records of every file. It checks that they are valid, that the two mates have the same read names, and which quality encoding each sample uses. A sample that fails is left out with a reason; the others are analysed.

## Simple Mode

- raw FastQC [quality check before trimming]
- fastp, or Cutadapt if fastp is not installed [adapter and quality trimming]
- 50 bp minimum read length [shortest read kept after trimming]
- post-trim FastQC [quality check after trimming]
- MultiQC [combined QC summary]
- reproducibility ZIP

The **Phred quality threshold** (Q20) trims reads; it is not a read filter. The two engines do not trim in the same way:

- fastp (`--cut_right --cut_right_window_size 4 --cut_right_mean_quality 20`) scans from the 5' end and cuts each read at the first 4-base window whose mean quality is below the threshold. It accepts 1 to 30 only.
- Cutadapt (`-q 20`) trims back from the 3' end with a running sum, so a short dip in the middle of a read is kept. ReadQraft accepts 0 to 40 for it; 0 turns quality trimming off.

fastp therefore usually removes more. fastp's separate read filter is pinned to its own defaults (`--qualified_quality_phred 15 --unqualified_percent_limit 40`) and does not follow this setting.

If a preset or Advanced Mode has changed a setting that Simple Mode does not show, it is named above the workflow summary, with a button to reset it.

## Adapters

- fastp detects adapters itself. For paired-end reads it also uses the overlap of the two mates.
- Cutadapt cannot detect adapters. It is given the Illumina TruSeq and Nextera / DNA Prep sequences and removes whichever matches best. For any other kit, type the adapter in Advanced Mode.
- A typed adapter replaces both. For paired-end data there is a second box for read 2; if it is blank, a TruSeq read 1 adapter gets its TruSeq read 2 partner and any other sequence is used for both mates.
- With **auto detect adapters** off and no sequence typed, no adapters are removed.

## Advanced Mode

Trimming engine, adapter sequences, quality trim window, poly-G trimming (automatic / force on / force off), poly-X trimming, quality encoding, thread count, intermediate files, methods text, and checksums. The window, poly-G and poly-X settings are fastp's and are switched off when Cutadapt will run.

## Results

For each sample: the count before and after trimming and the percentage kept. Paired-end samples are counted in **read pairs** and single-end samples in **reads**, with either engine. Samples that were left out are listed with the reason.

Below the table are the trimmed files, the project folder, the records of the run (commands, versions, checksums, methods text) and the reports. Trimmed files are in phred+33, except that Cutadapt leaves old phred+64 files in phred+64; the page says so when that is the case.

Running the same project again replaces its trimmed reads and reports.
