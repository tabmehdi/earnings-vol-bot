"""The one-off comparison script's pure parts (the API calls are the adapters')."""

import importlib.util
import json
from datetime import date
from pathlib import Path
from types import ModuleType

SCRIPT = Path(__file__).parents[1] / "scripts" / "compare_earnings_sources.py"


def script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("compare_earnings_sources", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_compare_counts_coverage_and_timing_agreement() -> None:
    nasdaq = {"FDX": "amc", "NKE": "amc", "MU": "amc", "ACN": "bmo"}
    other = {"FDX": "amc", "NKE": "unknown", "ACN": "bmo", "XYZ": "bmo"}

    c = script().compare(nasdaq, other)

    assert (c.listed, c.common, c.timing_agrees) == (4, 3, 2)
    assert (c.only_reference, c.only_other) == (("MU",), ("XYZ",))
    assert c.timing_pairs[("amc", "unknown")] == 1


def test_a_days_nasdaq_reports_come_from_its_list_and_the_one_before(tmp_path: Path) -> None:
    def save(seen_on: str, *rows: tuple[str, str, str]) -> None:
        lines = [json.dumps({"report_date": r, "symbol": s, "timing": t}) for r, s, t in rows]
        (tmp_path / f"seen={seen_on}.jsonl").write_text("\n".join(lines), encoding="utf-8")

    # Thursday's list holds Friday's BMO reports; Friday's holds its AMC ones and Monday's.
    save("2026-12-17", ("2026-12-17", "MU", "amc"), ("2026-12-18", "ACN", "bmo"))
    save("2026-12-18", ("2026-12-18", "FDX", "amc"), ("2026-12-21", "NKE", "bmo"))

    reports = script().nasdaq_reports(tmp_path, date(2026, 12, 18))

    assert reports == {"ACN": "bmo", "FDX": "amc"}
