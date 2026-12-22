"""Multi-day absences keep the hours field read-only."""

from __future__ import annotations

import re
from datetime import date

from tests.support import ChronoTest


def _hours_input(html: str, date_from: str) -> str:
    marker = f'name="date_from" value="{date_from}"'
    start = html.find(marker)
    if start < 0:
        raise AssertionError(f"row {date_from} missing")
    chunk = html[start : start + 800]
    match = re.search(r'<input type="text" name="hours"[^>]*>', chunk)
    if match is None:
        raise AssertionError(chunk)
    return match.group(0)


class AbsenceHoursFieldTests(ChronoTest):
    def setUp(self) -> None:
        super().setUp()
        self.register()
        self.user = self.app.config["USERS"].get_by_id(1)
        chronos = self.app.config["CHRONOS_REPO"].create("Standard", 8.0)
        today = date.today()
        self.app.config["USERS"].update_profile(
            self.user.id,
            self.user.username,
            self.user.first_name,
            self.user.last_name,
            chronos_id=chronos.id,
            start_year=today.year,
            start_month=today.month,
        )
        self.user = self.app.config["USERS"].get_by_id(1)
        self.today = today

    def _save(self, rows: list[dict]):
        token = self.csrf(f"/absences?year={self.today.year}&month={self.today.month}")
        data = {
            "csrf_token": token,
            "year": str(self.today.year),
            "month": str(self.today.month),
            "date_from": [row["date_from"] for row in rows],
            "date_to": [row["date_to"] for row in rows],
            "hours": [row.get("hours", "") for row in rows],
            "description": [row.get("description", "") for row in rows],
        }
        return self.client.post("/absences/save", data=data, follow_redirects=True)

    def test_multi_day_hours_are_readonly_and_ignored_on_save(self) -> None:
        start = date(self.today.year, self.today.month, 1).isoformat()
        end = date(self.today.year, self.today.month, 2).isoformat()
        single = date(self.today.year, self.today.month, 3).isoformat()
        saved = self._save(
            [
                {"date_from": start, "date_to": end, "hours": "3", "description": "Ferien"},
                {"date_from": single, "date_to": single, "hours": "2", "description": "Arzt"},
            ]
        )
        self.assertIn("Absenzen gespeichert.", saved.get_data(as_text=True))

        stored = self.app.config["ABSENCE_SVC"].absence_repo.list_for_month(
            self.user.id, self.today.year, self.today.month
        )
        by_start = {item.date_from.isoformat(): item for item in stored}
        self.assertIsNone(by_start[start].hours)
        self.assertEqual(by_start[single].hours, 2.0)

        page = self.client.get(f"/absences?year={self.today.year}&month={self.today.month}")
        html = page.get_data(as_text=True)
        self.assertIn("readonly", _hours_input(html, start))
        self.assertNotIn("readonly", _hours_input(html, single))

    def test_closed_month_keeps_every_hours_field_readonly(self) -> None:
        single = date(self.today.year, self.today.month, 3).isoformat()
        self._save([{"date_from": single, "date_to": single, "hours": "2", "description": "Arzt"}])
        self.app.config["TIME_SVC"].set_month_closed(
            self.user, self.today.year, self.today.month, True
        )
        page = self.client.get(f"/absences?year={self.today.year}&month={self.today.month}")
        html = page.get_data(as_text=True)
        self.assertIn("readonly", _hours_input(html, single))
        self.assertIn('name="date_from"', html)
        self.assertRegex(html, r'name="date_from"[^>]*readonly')
