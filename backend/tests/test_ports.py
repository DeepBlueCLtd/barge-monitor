"""FR-14, FR-15: no host clock or unseeded randomness outside the ports."""
import re
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "barge"


def test_only_the_clock_reads_the_host_clock():
    pat = re.compile(r"time\.(time|monotonic|perf_counter)\(|datetime\.(now|utcnow|today)\(")
    assert [p.name for p in SRC.glob("*.py") if p.name != "clock.py" and pat.search(p.read_text())] == []


def test_randomness_only_from_named_streams():
    pat = re.compile(r"\bimport random\b|np\.random\.(rand|randn|random|normal|uniform|seed)\(")
    assert [p.name for p in SRC.glob("*.py") if pat.search(p.read_text())] == []

