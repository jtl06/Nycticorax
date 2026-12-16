"""Nycti evaluations shared by the CLI and the on-demand Discord adapter."""

from pathlib import Path
import sysconfig


def benchmark_file(name: str) -> Path:
    """Resolve a fixture in an editable checkout or an installed distribution."""
    source = Path(__file__).resolve().parents[2] / "benchmarks" / name
    if source.is_file():
        return source
    return Path(sysconfig.get_path("data")) / "share" / "nycti" / "benchmarks" / name
