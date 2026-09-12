# Troubleshooting

## App Does Not Open

Restart the app. On macOS, check Gatekeeper prompts. On Windows, check Windows Defender or SmartScreen prompts.

## Backend Not Connected

ReadQraft starts a local backend on `127.0.0.1`. If the dashboard shows Backend not available, restart the app. Developers can run `npm run backend:dev` to inspect backend startup errors.

## Tool Missing

FastQC was not found [the app could not locate the quality-check tool]. The Tool setup panel at the top of the main window lists every tool, its version and its path. Install the missing tool with the bundled environment (`npm run tools:install`) or with conda, then restart ReadQraft. ReadQraft will refuse to run rather than produce placeholder output; development mock mode (`READQRAFT_ALLOW_MOCK_TOOLS=1`) is for developers only and marks every file it writes.

## FASTQ Pair Not Detected

Use common R1/R2 naming patterns such as `Sample_R1.fastq.gz` and `Sample_R2.fastq.gz`. If an R2 file is missing [paired-end reads require both forward and reverse files], ReadQraft skips that sample with a warning and analyses the rest. Add the matching file, or rename the file without a mate marker to analyse it as single-end.

## A File Was Renamed On Upload

Filenames are sanitised, so `Phage A_R1.fastq.gz` and `Phage_A_R1.fastq.gz` would otherwise collide. ReadQraft resolves the collision by appending `_1`, `_2` and tells you which file was renamed. Use **Remove these files and start over** in the Select reads panel if that is not what you wanted.

## Analysis Failed

Open View technical log. The main UI explains what happened and why it matters; the technical log includes stdout/stderr and return codes.

## Reports Not Opening

Confirm the analysis completed and that report files exist in the project folder. MultiQC requires the `multiqc` command for real reports.

## Large Files Are Slow

Large FASTQ.gz files can take time to trim and re-check. Increase thread count [number of CPU cores used] in Advanced Mode if your computer has available cores. Checksums cover the report, log and reproducibility files by default; tick "checksum read files" in Advanced Mode to also hash every raw and trimmed FASTQ, which is thorough but slow on large datasets.

## Windows Security Warning

Unsigned development builds can trigger SmartScreen. Signed installers are documented as future distribution work.

## macOS Gatekeeper Warning

Unsigned development builds can trigger Gatekeeper. Signed and notarized builds require Apple developer certificates and are documented as future distribution work.
