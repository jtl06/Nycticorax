"""Assemble immutable run evidence and refresh the user-visible latest reports."""
from pathlib import Path
import shutil
import subprocess

ROOT = Path(__file__).resolve().parents[3]
OUT = ROOT / "benchmarks/results/2026-11-14-market-live"
CANONICAL = Path("/Users/jacenli/Documents/Discord bot")
summary = (OUT / "README.md").read_text()
(OUT / "results.md").write_text(summary + "\n\n" + (OUT / "after-results.md").read_text()
    + "\n\n" + (OUT / "canary-completed-results.md").read_text())
(OUT / "traces.md").write_text("# Raw Market Benchmark Traces\n\n"
    "Full completed-attempt dumps; before batch and canaries were interrupted as described in README.md.\n\n"
    + "\n\n".join((OUT / name).read_text() for name in
                   ("before-traces.md", "after-traces.md", "canary-completed-traces.md")))
patch = subprocess.run(["git", "diff", "--", "src/nycti/chat/tools/stock_workflows.py",
    "tests/test_market_analysis.py", "tests/test_benchmark_privacy.py", "src/nycti/changelog.md"],
    cwd=ROOT, text=True, capture_output=True, check=True).stdout
(OUT / "candidate.patch").write_text(patch)
for name in ("run.py", "archive.py", "finalize.py"):
    shutil.copyfile(Path(__file__).with_name(name), OUT / name)
for root in (ROOT, CANONICAL):
    archive = root / "benchmarks/results/2026-11-14-market-live"
    if root != ROOT:
        shutil.copytree(OUT, archive, dirs_exist_ok=True)
    latest = root / "benchmarks/results/latest"
    latest.mkdir(parents=True, exist_ok=True)
    for name in ("results.md", "traces.md"):
        old = latest / name
        backup = archive / "prior-latest" / name
        if old.exists() and not backup.exists():
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(old, backup)
        content = (archive / name).read_text()
        if name == "results.md":
            for artifact in archive.iterdir():
                if artifact.is_file():
                    content = content.replace("](" + artifact.name + ")",
                        "](../2026-11-14-market-live/" + artifact.name + ")")
        old.write_text(content)
print("Saved archive and latest reports in both worktrees.")
