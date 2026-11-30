"""docs/tools.md is generated from the server's tool list; fail if someone changes a
tool docstring or parameter without regenerating it (scripts/gen_tools_doc.py)."""
import importlib.util
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def test_tools_doc_is_up_to_date():
    spec = importlib.util.spec_from_file_location("gen_tools_doc", REPO / "scripts" / "gen_tools_doc.py")
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    current = (REPO / "docs" / "tools.md").read_text()
    assert gen.build() == current, "docs/tools.md is stale: run .venv/bin/python scripts/gen_tools_doc.py"
