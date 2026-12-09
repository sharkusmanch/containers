"""The documented /v1/match throughput matches what was measured on real data (review 2026-12-08)."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_match_throughput_figures_are_the_measured_ones():
    readme = (ROOT / "README.md").read_text()
    api = (ROOT / "gamelib" / "api.py").read_text()
    for text in (readme, api):
        assert "0.1-0.2" not in text and "~10 s" not in text
        assert "0.7 s" in text and "1.5 s" in text and "difflib" in text
    assert "at most ~10 titles per request" in readme
