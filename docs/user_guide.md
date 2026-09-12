# ReadQraft User Guide

## Dashboard

Screenshot placeholder: dashboard with backend status, New analysis, Open previous analysis, View example workflow, and Settings.

## Selecting FASTQ Files

Use the file picker or drag-and-drop FASTQ files [raw sequencing read files]. ReadQraft detects common paired-end naming patterns including `_R1/_R2`, `_1/_2`, `.R1/.R2`, and forward/reverse.

Screenshot placeholder: upload panel with detected pairing table.

## Simple Mode

Simple Mode uses good defaults for Illumina short-read data:

- raw FastQC [quality check before trimming]
- fastp [adapter and quality trimming]
- Q20 Phred quality threshold. This is a **3' quality trim**, not a read filter:
  fastp is run with `--cut_right --cut_right_window_size 4 --cut_right_mean_quality 20`
  and Cutadapt with `-q 20`, so the control means the same thing on macOS and Windows.
  fastp's separate read-level quality filter is pinned to its own defaults
  (`--qualified_quality_phred 15 --unqualified_percent_limit 40`) and does not follow this slider.
- 50 bp minimum read length [shortest read kept after trimming]
- post-trim FastQC [quality check after trimming]
- MultiQC [combined QC summary]
- reproducibility ZIP

Screenshot placeholder: Simple Mode workflow summary.

## Advanced Mode

Advanced Mode exposes trimming engine, adapter sequence, auto-detect adapters, quality trim window, poly-G trimming (automatic / force on / force off), poly-X trimming, quality encoding, thread count, intermediate files, methods text, and checksums.

Screenshot placeholder: Advanced Mode settings.

## Results

The Results page shows reads before trimming [raw input reads], reads after trimming [retained reads], read retention percentage [percentage of reads kept], report links, and downloads.

Screenshot placeholder: results table and downloads.
