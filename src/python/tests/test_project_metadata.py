import tomllib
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


def test_mypy_gate_includes_tests_with_relaxed_untyped_policy():
    config = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    mypy = config["tool"]["mypy"]
    assert "src/python/tests" in mypy["files"]
    tests_overrides = [
        override
        for override in mypy.get("overrides", [])
        if "tests.*" in override.get("module", [])
    ]
    assert len(tests_overrides) == 1
    override = tests_overrides[0]
    assert set(override["module"]) == {"tests", "tests.*"}
    assert override["disallow_untyped_defs"] is False
    assert override["check_untyped_defs"] is False
    assert override["disable_error_code"] == ["annotation-unchecked"]
    for permissive_flag in ("ignore_errors", "ignore_missing_imports"):
        assert override.get(permissive_flag, False) is False


def test_mypy_gate_lists_all_package_modules():
    config = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    mypy_files = set(config["tool"]["mypy"]["files"])
    package_files = {
        path.relative_to(REPO_ROOT).as_posix()
        for path in (REPO_ROOT / "src" / "python" / "hw_genie").rglob("*.py")
        if "__pycache__" not in path.parts
    }
    assert package_files <= mypy_files
