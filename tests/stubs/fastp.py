"""Stand-in for fastp in the tests: keeps 9 reads in 10.

Like fastp it counts R1 and R2 reads together in its JSON, and exits on a
quality threshold outside 1 to 30 (fastp v1.3.6, src/options.cpp).
"""
import gzip
import json
import sys

args = sys.argv


def value(flag):
    return args[args.index(flag) + 1]


if "--cut_right" in args and not 1 <= int(value("--cut_right_mean_quality")) <= 30:
    sys.exit(
        "ERROR: the mean quality requirement for cutting by quality (--cut_right_mean_quality) "
        "should be 1 ~ 30, suggest 15 ~ 20."
    )

total = kept = 0
for source, target in (("-i", "-o"), ("-I", "-O")):
    if source not in args:
        continue
    with gzip.open(value(source), "rt") as handle:
        lines = handle.read().splitlines()
    with gzip.open(value(target), "wt") as handle:
        for index in range(len(lines) // 4):
            total += 1
            if index % 10:
                kept += 1
                handle.write("\n".join(lines[4 * index : 4 * index + 4]) + "\n")
summary = {"before_filtering": {"total_reads": total}, "after_filtering": {"total_reads": kept}}
with open(value("--json"), "w") as handle:
    json.dump({"summary": summary}, handle)
with open(value("--html"), "w") as handle:
    handle.write("stub")
