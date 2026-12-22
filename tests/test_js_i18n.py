"""The translation helper must stay callable in the browser scripts."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

_JS = Path(__file__).resolve().parents[1] / "static" / "js"
# A local tr hides the translation function. The function declaration itself is allowed.
_SHADOW = re.compile(
    r"""(?:\b(?:var|let|const)\s+tr\b|\bfunction\s*\(\s*tr\b|\(\s*tr\s*\)\s*=>)"""
)


class TranslationHelperShadowTests(unittest.TestCase):
    def test_scripts_do_not_shadow_the_translation_helper(self) -> None:
        files = sorted(_JS.glob("*.js"))
        self.assertTrue(files)
        offenders = []
        for path in files:
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
                if _SHADOW.search(line):
                    offenders.append(f"{path.name}:{number}: {line.strip()}")
        self.assertEqual(offenders, [])

    def test_added_absence_row_escapes_the_delete_title(self) -> None:
        source = (_JS / "app.js").read_text(encoding="utf-8")
        self.assertIn('escapeAttr(tr("Löschen"))', source)
        self.assertNotIn('title="\' + tr("Löschen")', source)

    def test_absence_hours_toggle_with_the_date_range(self) -> None:
        source = (_JS / "app.js").read_text(encoding="utf-8")
        self.assertIn("function syncAbsenceHours(row)", source)
        self.assertIn('document.addEventListener("input", onAbsenceDateChange)', source)
        self.assertIn('document.addEventListener("change", onAbsenceDateChange)', source)
        self.assertIn("hoursEl.readOnly = true", source)
        self.assertIn('hoursEl.value = ""', source)
        self.assertIn("hoursEl.readOnly = false", source)
        self.assertIn("syncAbsenceHours(row)", source)
