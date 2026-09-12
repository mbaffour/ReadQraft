# Methods Template

ReadQraft does not fill in a fixed template. The methods paragraph in
`reproducibility/methods.txt` is rendered from the command line that was actually
executed, so it always describes the flags in `reproducibility/commands.txt`.

A fastp run produces, for example:

> Raw FASTQ reads were assessed using FastQC (`{fastqc_version}`). Adapter and quality trimming
> were performed using fastp (`{fastp_version}`), as follows: adapters were detected automatically
> from overlapping read pairs (--detect_adapter_for_pe); 3' ends were quality-trimmed with a
> sliding window (--cut_right --cut_right_window_size 4 --cut_right_mean_quality 20); reads with
> more than 40% of bases below Q15 were discarded (--qualified_quality_phred /
> --unqualified_percent_limit); poly-G tail trimming was left to fastp's automatic two-colour
> instrument detection; reads shorter than 50 bp after trimming were discarded
> (--length_required 50). Trimmed reads were reassessed using FastQC, and QC summaries were
> aggregated using MultiQC (`{multiqc_version}`). Tool versions, the full command lines, logs, and
> file checksums were recorded for reproducibility and are included in the ReadQraft
> reproducibility package.

If a flag was not passed, it does not appear in the paragraph.

A reference list for the tools that ran is appended automatically (FastQC, the trimming engine used, MultiQC, and ReadQraft itself). See `CITATION.cff` at the repository root for ReadQraft's own citation metadata.
