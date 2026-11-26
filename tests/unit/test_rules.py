import re
from pathlib import Path

from ctxbook.rules import MEMORY_RULE

README = Path(__file__).resolve().parents[2] / "README.md"


def test_memory_rule_matches_the_readme_exactly() -> None:
    text = README.read_text(encoding="utf-8")
    match = re.search(r"```markdown\n(# Memory \(ctxbook\)\n.*?)```", text, re.S)
    assert match is not None, "memory rule block not found in README.md"
    assert match.group(1) == MEMORY_RULE
