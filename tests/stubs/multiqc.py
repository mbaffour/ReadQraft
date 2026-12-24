"""Stand-in for MultiQC in the tests."""
import pathlib
import sys

(pathlib.Path(sys.argv[sys.argv.index("-o") + 1]) / "multiqc_report.html").write_text("stub")
