"""Every relative link between the docs points at a file that exists, and every #anchor at a heading."""

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _checker():
    spec = importlib.util.spec_from_file_location("check_docs_links", ROOT / "scripts" / "check_docs_links.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_docs_links_resolve():
    mod = _checker()
    errors = [e for f in mod.doc_files() for e in mod.check(f)]
    assert not errors, "\n".join(errors)


def test_checker_catches_a_missing_anchor(tmp_path):
    mod = _checker()
    (tmp_path / "a.md").write_text("# A\n\n## Real heading\n")
    (tmp_path / "b.md").write_text("[ok](a.md#real-heading) [bad](a.md#gone) [missing](nope.md)\n")
    mod.ROOT = tmp_path
    errors = mod.check(tmp_path / "b.md")
    assert len(errors) == 2 and "#gone" in errors[0] and "nope.md" in errors[1]
