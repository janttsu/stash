"""The link-check prompt accepts the ids on the same line as k."""
import importlib.util
from pathlib import Path

_path = Path(__file__).parents[1] / "scripts" / "stash-linkcheck.py"
_spec = importlib.util.spec_from_file_location("stash_linkcheck", _path)
linkcheck = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(linkcheck)


def test_keep_ids_can_be_given_on_the_k_line():
    assert linkcheck.keep_answer("k 5127") == {5127}
    assert linkcheck.keep_answer("k #5127") == {5127}
    assert linkcheck.keep_answer("k5127") == {5127}
    assert linkcheck.keep_answer("K 5127, 6001") == {5127, 6001}
    assert linkcheck.keep_answer("keep 12 40") == {12, 40}
    assert linkcheck.keep_answer("k") == set()
    assert linkcheck.keep_answer("keep") == set()
    assert linkcheck.keep_answer("y") is None
    assert linkcheck.keep_answer("n") is None
    assert linkcheck.keep_answer("kitchen") is None
