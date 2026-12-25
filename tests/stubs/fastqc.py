"""Stand-in for FastQC in the tests: plumbing only, no analysis."""
import gzip
import os
import pathlib
import sys
import time

args = sys.argv[1:]
out = pathlib.Path(args[args.index("-o") + 1])
bad = 0
for name in args[: args.index("-o")]:
    path = pathlib.Path(name)
    time.sleep(float(os.environ.get("STUB_FASTQC_SECONDS", "0")))
    try:
        with gzip.open(path, "rb") as handle:
            handle.read()
    except (OSError, EOFError) as error:
        print(f"Failed to process {path.name}: {error}", file=sys.stderr)
        bad += 1
        continue
    stem = path.name[: -len(".fastq.gz")]
    (out / f"{stem}_fastqc.zip").write_bytes(b"")
    (out / f"{stem}_fastqc.html").write_text("stub report of " + path.name)
sys.exit(1 if bad else 0)
