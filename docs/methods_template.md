# Methods Template

ReadQraft does not fill in a fixed template. The methods paragraph in
`reproducibility/methods.txt` is rendered from the command line that was actually
executed, so it always describes the flags in `reproducibility/commands.txt`.

A fastp run produces, for example:

> Raw FASTQ reads were assessed using FastQC (version `{x}`). Adapter and quality trimming were
> performed using fastp (version `{x}`), as follows: adapters were trimmed by fastp's overlap analysis
> of each read pair; adapter sequences were also detected automatically from the reads and trimmed
> (--detect_adapter_for_pe); reads were scanned from the 5' end with a 4 bp sliding window and cut from
> the first window with a mean quality below Q20 to the 3' end (--cut_right ...); read pairs in which
> either read had more than 40% of bases below Q15 (...) or more than 5 N bases (fastp's default) were
> discarded; poly-G tail trimming was left to fastp's automatic two-colour instrument detection; read
> pairs with either read shorter than 50 bp after trimming were discarded (--length_required 50).
> Trimmed reads were reassessed using FastQC, and QC summaries were aggregated using MultiQC
> (version `{x}`). ...

When samples were trimmed by different commands (paired-end and single-end, or different quality
encodings), each group is described separately with its sample names. Samples that were left out are named.

If a flag was not passed, it does not appear in the paragraph, except where a tool's own default matters (fastp's N filter and adapter detection).

A reference list for the tools that ran is appended automatically (FastQC, the trimming engine used, MultiQC if it made a report, and ReadQraft itself). See `CITATION.cff` at the repository root for ReadQraft's own citation metadata.
