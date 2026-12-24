# Troubleshooting

## App Does Not Open

Restart the app. On macOS, check Gatekeeper prompts. On Windows, check Windows Defender or SmartScreen prompts.

## Backend Not Connected

ReadQraft starts a local backend on `127.0.0.1`. If the dashboard shows Backend not available, restart the app. Developers can run `npm run backend:dev` to inspect backend startup errors.

## Tool Missing

FastQC was not found [the app could not locate the quality-check tool]. The Tool setup panel at the top of the main window lists every tool, its version and its path. Install the missing tool with the bundled environment (`npm run tools:install`) or with conda, then restart ReadQraft. ReadQraft will refuse to run rather than produce placeholder output; development mock mode (`READQRAFT_ALLOW_MOCK_TOOLS=1`) is for developers only and marks every file it writes.

## FASTQ Pair Not Detected

Use common R1/R2 naming patterns such as `Sample_R1.fastq.gz` and `Sample_R2.fastq.gz`. If an R2 file is missing [paired-end reads require both forward and reverse files], ReadQraft skips that sample with a warning and analyses the rest. Add the matching file, or tick "Analyse files without a mate as single-end" if it is a single-end library (bcl2fastq names those `*_R1_001.fastq.gz` too).

The last R1/R2 in a name is the mate, so `WT_R1_R2.fastq.gz` is mate 2 of `WT_R1`. `WT_R1_2.fastq.gz` can mean replicate 1, mate 2 or mate 1, number 2; ReadQraft pairs the files whose read names match. If the read names fit both, it uses R1/R2 as the mate and says so under the sample. Lanes and `_001`/`_002` chunks are not merged; each is its own sample.

## Two Files "Are Not Mates Of The Same Library"

`rep_1.fastq.gz` and `rep_2.fastq.gz` are the usual names of the two mates of one paired-end run, so ReadQraft pairs them, then compares the read names in both files. If they differ, the sample is left out, because trimming unrelated files as a pair gives wrong results without any error. Rename single-end replicates to `rep1`, `rep2` and add them again.

## A File Was Renamed On Upload

Filenames are sanitised, so `Phage A_R1.fastq.gz` and `Phage_A_R1.fastq.gz` would otherwise collide. ReadQraft resolves the collision by adding `_copy2` before the mate marker (`Phage_A_copy2_R1.fastq.gz`) and tells you which file was renamed. Capital letters and the extension are ignored when names are compared. Use **Remove these files and start over** in the Select reads panel if that is not what you wanted.

## Analysis Failed

Open View technical log. The page says what failed; the technical log adds the last lines the tool printed. The command log of a failed or cancelled run can be downloaded, and `logs/commands.json` in the project folder has every command with its return code and output. One bad file leaves out only its own sample; the others are analysed.

## Reports Not Opening

Confirm the analysis completed and that report files exist in the project folder. MultiQC requires the `multiqc` command for real reports. If MultiQC fails, the run still completes: the trimmed reads and the separate reports are listed, and a warning says why there is no combined report.

## Large Files Are Slow

Large FASTQ.gz files can take time to trim and re-check. Increase thread count [number of CPU cores used] in Advanced Mode if your computer has available cores. Raw files are hashed while they are added, and those hashes are written to `checksums.tsv`. Tick "checksum read files" in Advanced Mode to hash the raw and trimmed FASTQ files again after the run, which is slow on large datasets.

## Windows Security Warning

Unsigned development builds can trigger SmartScreen. Signed installers are documented as future distribution work.

## macOS Gatekeeper Warning

Unsigned development builds can trigger Gatekeeper. Signed and notarized builds require Apple developer certificates and are documented as future distribution work.
