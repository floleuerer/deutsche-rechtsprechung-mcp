import os
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO_ROOT, "prepare_data"))

from xml_to_md import convert_xml_to_md_text  # noqa: E402


class TestXmlToMd(unittest.TestCase):
    def _convert_xml_str(self, xml_content):
        with tempfile.NamedTemporaryFile("w", suffix=".xml", encoding="utf-8", delete=False) as f:
            f.write(xml_content)
            path = f.name
        try:
            return convert_xml_to_md_text(path)
        finally:
            os.unlink(path)

    def test_ragged_tables_do_not_raise_index_error(self):
        xml = """<?xml version="1.0" encoding="UTF-8"?>
        <dokument>
            <doknr>TEST0001</doknr>
            <gertyp>BGH</gertyp>
            <entsch-datum>20250115</entsch-datum>
            <aktenzeichen>IX ZR 1/25</aktenzeichen>
            <doktyp>Urteil</doktyp>
            <gruende>
                <table>
                    <tr><th>A</th><th>B</th><th>C</th></tr>
                    <tr><td>only-one</td></tr>
                    <tr><td>x</td><td>y|z</td><td>w</td><td>extra</td></tr>
                </table>
            </gruende>
            <identifier>http://www.rechtsprechung-im-internet.de/jportal/?docid=jb-TEST0001</identifier>
        </dokument>"""
        md, meta = self._convert_xml_str(xml)
        self.assertEqual(meta["doknr"], "TEST0001")
        self.assertEqual(meta["doktyp"], "Urteil")
        self.assertEqual(
            meta["url"],
            "https://www.rechtsprechung-im-internet.de/jportal/?docid=jb-TEST0001",
        )
        # Empty titelzeile gets a meaningful fallback title
        self.assertIn("BGH Urteil vom 15.01.2025", meta["title"])
        # Trailing extra column preserved and pipe escaped
        self.assertIn("extra", md)
        self.assertIn(r"y\|z", md)

    def test_section_headings_and_invalid_colspan(self):
        xml = """<?xml version="1.0" encoding="UTF-8"?>
        <dokument>
            <doknr>TEST0002</doknr>
            <gertyp>BVerfG</gertyp>
            <entsch-datum>20240501</entsch-datum>
            <aktenzeichen>1 BvR 10/24</aktenzeichen>
            <titelzeile><p>Verfassungsbeschwerde</p></titelzeile>
            <sonstosatz><p>Orientierungstext</p></sonstosatz>
            <abwmeinung><p>Sondervotum</p></abwmeinung>
            <sonstlt><p>Langtext</p></sonstlt>
            <gruende>
                <table>
                    <tr><td colspan="invalid">Col1</td><td></td><td>Col3</td></tr>
                </table>
            </gruende>
        </dokument>"""
        md, meta = self._convert_xml_str(xml)
        self.assertEqual(meta["title"], "Verfassungsbeschwerde")
        self.assertIn("## Sonstiger Orientierungssatz", md)
        self.assertIn("## Abweichende Meinung", md)
        self.assertIn("## Sonstiger Langtext", md)
        self.assertNotIn("Sonstosatz?", md)
        self.assertNotIn("Abwmeinung?", md)
        self.assertNotIn("Sonstlt?", md)
        # Empty middle column stripped
        self.assertIn("| Col1 | Col3 |", md)

    def test_real_previously_failing_decision_xml(self):
        sample = os.path.join(
            REPO_ROOT,
            "prepare_data",
            "data",
            "extracted",
            "jb-JURE129012223",
            "jb-JURE129012223.xml",
        )
        if not os.path.exists(sample):
            self.skipTest("Local sample corpus not present")
        md, meta = convert_xml_to_md_text(sample)
        self.assertEqual(meta["doknr"], "JURE129012223")
        self.assertTrue(len(md) > 100)


if __name__ == "__main__":
    unittest.main()
