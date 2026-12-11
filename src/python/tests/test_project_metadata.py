from importlib.metadata import metadata
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_license_expression_is_mit():
    md = metadata("hw-genie")
    assert md["License-Expression"] == "MIT"
    assert "LICENSE" in md.get_all("License-File", [])


def test_package_license_file_matches_repo_root():
    assert (REPO_ROOT / "src" / "python" / "LICENSE").read_bytes() == (
        REPO_ROOT / "LICENSE"
    ).read_bytes()
