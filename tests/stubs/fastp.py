"""Stand-in for fastp in the tests: keeps 9 reads in 10.

Like fastp it counts R1 and R2 reads together in its JSON.
"""
import gzip
import json
import sys

args = sys.argv


def value(flag):
    return args[args.index(flag) + 1]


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
