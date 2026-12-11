"""Which code may know about risk. The posting path must not even load it."""

import re
import subprocess
import sys
from pathlib import Path

import pytest

import veriledger

PACKAGE = Path(veriledger.__file__).parent
SOURCES = {path.relative_to(PACKAGE).as_posix(): path for path in PACKAGE.rglob("*.py")}


def loaded_after_importing(*modules: str) -> list[str]:
    """What a fresh interpreter holds after importing `modules`."""
    code = (
        f"import sys, {', '.join(modules)}; "
        "print(*sorted(m for m in sys.modules if m.startswith("
        "('veriledger.risk', 'sklearn', 'numpy', 'scipy'))))"
    )
    finished = subprocess.run(  # noqa: S603  (this interpreter, a literal program)
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=True
    )
    return finished.stdout.split()


def test_the_ledger_intake_and_the_posting_worker_load_no_risk_code() -> None:
    assert (
        loaded_after_importing(
            "veriledger.ledger.service",
            "veriledger.intake.service",
            "veriledger.events.posting",
            "veriledger.events.__main__",
        )
        == []
    )


def test_the_api_loads_no_model_library() -> None:
    loaded = loaded_after_importing("veriledger.app")
    assert [m for m in loaded if not m.startswith("veriledger.risk")] == []


def imports_of(source: Path, pattern: str) -> bool:
    return bool(re.search(rf"^\s*(from|import)\s+({pattern})\b", source.read_text("utf-8"), re.M))


@pytest.mark.parametrize("folder", ["ledger", "intake", "events"])
def test_the_money_path_never_imports_the_risk_package(folder: str) -> None:
    importing = [
        name
        for name, path in SOURCES.items()
        if name.startswith(f"{folder}/")
        and imports_of(path, r"veriledger\.risk|veriledger\s+import\s+.*\brisk")
    ]
    assert importing == []


def test_only_the_risk_package_imports_the_model_libraries() -> None:
    importing = [
        name
        for name, path in SOURCES.items()
        if not name.startswith("risk/") and imports_of(path, "sklearn|numpy|scipy")
    ]
    assert importing == []
