"""Tests for tools/sync_vesting.py stdlib StockExport.xlsx / CSV / JSON parser."""
from __future__ import annotations

import tempfile
import unittest
import zipfile
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))

import sync_vesting  # noqa: E402


def _write_minimal_xlsx(path: Path) -> None:
    """Create a realistic minimal StockExport.xlsx with Award Summary + Vest Schedules."""
    workbook_xml = """<?xml version="1.0" encoding="UTF-8"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
          xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <sheets>
    <sheet name="Award Summary" sheetId="1" r:id="rId1"/>
    <sheet name="Vest Schedules" sheetId="2" r:id="rId2"/>
  </sheets>
</workbook>"""

    rels_xml = """<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Target="worksheets/sheet1.xml"/>
  <Relationship Id="rId2" Target="worksheets/sheet2.xml"/>
</Relationships>"""

    shared_strings_xml = """<?xml version="1.0" encoding="UTF-8"?>
<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="7" uniqueCount="7">
  <si><t>Award Type</t></si>
  <si><t>Vest Date</t></si>
  <si><t>Vest Shares</t></si>
  <si><t>Status</t></si>
  <si><t>FY25 Annual</t></si>
  <si><t>Unvested</t></si>
  <si><t>Cancelled</t></si>
</sst>"""

    sheet1_xml = """<?xml version="1.0" encoding="UTF-8"?>
<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <sheetData>
    <row r="1"><c r="A1" t="s"><v>0</v></c></row>
  </sheetData>
</worksheet>"""

    # Excel serial 46173 = 2026-05-31, 46265 = 2026-08-31
    sheet2_xml = """<?xml version="1.0" encoding="UTF-8"?>
<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <sheetData>
    <row r="1">
      <c r="A1" t="s"><v>0</v></c>
      <c r="B1" t="s"><v>1</v></c>
      <c r="C1" t="s"><v>2</v></c>
      <c r="D1" t="s"><v>3</v></c>
    </row>
    <row r="2">
      <c r="A2" t="s"><v>4</v></c>
      <c r="B2"><v>46173</v></c>
      <c r="C2"><v>42.5</v></c>
      <c r="D2" t="s"><v>5</v></c>
    </row>
    <row r="3">
      <c r="A3" t="s"><v>4</v></c>
      <c r="B3"><v>46265</v></c>
      <c r="C3"><v>99</v></c>
      <c r="D3" t="s"><v>6</v></c>
    </row>
  </sheetData>
</worksheet>"""

    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", rels_xml)
        zf.writestr("xl/sharedStrings.xml", shared_strings_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet1_xml)
        zf.writestr("xl/worksheets/sheet2.xml", sheet2_xml)


class VestingSyncTests(unittest.TestCase):
    def test_parses_stock_export_xlsx_vest_schedules_sheet(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            xlsx = Path(tmp) / "StockExport.xlsx"
            _write_minimal_xlsx(xlsx)
            schedule = sync_vesting.parse_vesting_file(xlsx, default_symbol="MSFT")
            self.assertEqual(schedule["symbol"], "MSFT")
            self.assertEqual(len(schedule["vests"]), 1)
            self.assertEqual(
                schedule["vests"][0],
                {
                    "date": "2026-05-31",
                    "symbol": "MSFT",
                    "shares": 42.5,
                    "award": "FY25 Annual",
                },
            )

    def test_reads_worker_base_from_repo_config(self) -> None:
        base = sync_vesting.read_worker_base_from_repo()
        self.assertTrue(base.startswith("https://"), f"unexpected WORKER_BASE: {base!r}")

    def test_normalize_passphrase_matches_worker(self) -> None:
        self.assertEqual(
            sync_vesting.normalize_passphrase("It’s a lovely day, isn't it?"),
            "itsalovelydayisntit",
        )

    def test_parse_annual_base_pay_from_cash_lines(self) -> None:
        lines = [
            "Total cash compensation",
            "310,000\u00a0usd",
            "250,000\u00a0USD",
            "Annual base pay",
            "60,000\u00a0USD",
            "Annual bonus",
        ]
        self.assertEqual(
            sync_vesting.parse_annual_base_pay_from_lines(lines),
            (250000.0, "USD"),
        )


if __name__ == "__main__":
    unittest.main()
