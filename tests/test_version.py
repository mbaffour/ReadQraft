"""REA-R1-36: one version number everywhere."""
import json
import re
from pathlib import Path

from app import __version__
from app.config import APP_VERSION

ROOT = Path(__file__).resolve().parents[1]


def test_every_version_is_the_same():
    lock = json.loads((ROOT / "package-lock.json").read_text(encoding="utf-8"))
    found = {
        "config.py": APP_VERSION,
        "CITATION.cff": re.search(r"^version: (\S+)$", (ROOT / "CITATION.cff").read_text(encoding="utf-8"), re.M).group(1),
        "CHANGELOG.md": re.search(r"^## (\S+)", (ROOT / "CHANGELOG.md").read_text(encoding="utf-8"), re.M).group(1),
        "package-lock.json": lock["version"],
        **{f"lock {name or 'root'}": lock["packages"][name]["version"] for name in ("", "frontend", "desktop")},
        **{
            f"{name}package.json": json.loads((ROOT / name / "package.json").read_text(encoding="utf-8"))["version"]
            for name in ("", "frontend/", "desktop/")
        },
    }
    assert set(found.values()) == {__version__}, found
