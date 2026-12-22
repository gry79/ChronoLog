"""Absences may be planned ahead; time entry may not."""

from __future__ import annotations

from datetime import date

from app.services.time_utils import month_days, next_month
from tests.support import ChronoTest


def _weekday(year: int, month: int) -> date:
    for day in month_days(year, month):
        if day.weekday() < 5:
            return day
    raise AssertionError(f"no weekday in {year}-{month}")


def _add_months(year: int, month: int, count: int) -> tuple[int, int]:
    for _ in range(count):
        year, month = next_month(year, month)
    return year, month


class FutureAbsenceTests(ChronoTest):
    def setUp(self) -> None:
        super().setUp()
        self.register()
        self.user = self.app.config["USERS"].get_by_id(1)
        self.chronos = self.app.config["CHRONOS_REPO"].create("Standard", 8.0)
        today = date.today()
        self.app.config["USERS"].update_profile(
            self.user.id,
            self.user.username,
            self.user.first_name,
            self.user.last_name,
            chronos_id=self.chronos.id,
            start_year=today.year - 1,
            start_month=1,
            initial_balance=0.0,
        )
        self.user = self.app.config["USERS"].get_by_id(1)
        self.today = today

    def _save_absence(self, year: int, month: int, day: date, description: str):
        token = self.csrf(f"/absences?year={year}&month={month}")
        return self.client.post(
            "/absences/save",
            data={
                "csrf_token": token,
                "year": str(year),
                "month": str(month),
                "date_from": day.isoformat(),
                "date_to": day.isoformat(),
                "hours": "",
                "description": description,
            },
            follow_redirects=True,
        )

    def test_future_absences_can_be_created_edited_and_deleted(self) -> None:
        targets = [
            _add_months(self.today.year, self.today.month, 1),
            _add_months(self.today.year, self.today.month, 3),
            (self.today.year + 1, 1),
        ]
        for year, month in targets:
            page = self.client.get(f"/absences?year={year}&month={month}")
            text = page.get_data(as_text=True)
            self.assertEqual(page.status_code, 200)
            self.assertIn(f'name="year" value="{year}"', text)
            self.assertIn(f'name="month" value="{month}"', text)
            self.assertIn("Speichern", text)

            day = _weekday(year, month)
            created = self._save_absence(year, month, day, "Ferien")
            self.assertIn("Absenzen gespeichert.", created.get_data(as_text=True))
            listed = self.app.config["ABSENCE_SVC"].list_for_month(self.user, year, month)
            self.assertEqual(len(listed), 1)
            self.assertEqual(listed[0]["description"], "Ferien")

            edited = self._save_absence(year, month, day, "Ferien verschoben")
            self.assertIn("Absenzen gespeichert.", edited.get_data(as_text=True))
            listed = self.app.config["ABSENCE_SVC"].list_for_month(self.user, year, month)
            self.assertEqual(listed[0]["description"], "Ferien verschoben")

            token = self.csrf(f"/absences?year={year}&month={month}")
            deleted = self.client.post(
                "/absences/save",
                data={"csrf_token": token, "year": str(year), "month": str(month)},
                follow_redirects=True,
            )
            self.assertIn("Absenzen gespeichert.", deleted.get_data(as_text=True))
            self.assertEqual(
                self.app.config["ABSENCE_SVC"].list_for_month(self.user, year, month),
                [],
            )

    def test_absence_navigation_reaches_the_next_year(self) -> None:
        year, month = self.today.year, self.today.month
        response = self.client.get(
            f"/absences/nav?year={year}&month={month}&dir=next",
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 302)
        ny, nm = next_month(year, month)
        self.assertIn(f"year={ny}", response.headers["Location"])
        self.assertIn(f"month={nm}", response.headers["Location"])

    def test_time_entry_stays_blocked_for_a_future_month(self) -> None:
        year, month = next_month(self.today.year, self.today.month)
        page = self.client.get(f"/time?year={year}&month={month}")
        text = page.get_data(as_text=True)
        self.assertEqual(page.status_code, 200)
        self.assertIn(f'name="year" value="{self.today.year}"', text)
        self.assertIn(f'name="month" value="{self.today.month}"', text)
        self.assertNotIn(f'name="year" value="{year}"', text)

        token = self.csrf("/time")
        saved = self.client.post(
            "/time/save",
            data={
                "csrf_token": token,
                "year": str(year),
                "month": str(month),
            },
            follow_redirects=True,
        )
        self.assertIn("ausserhalb des erlaubten Bereichs", saved.get_data(as_text=True))

    def test_closed_month_still_blocks_absences(self) -> None:
        year, month = self.today.year, self.today.month
        day = _weekday(year, month)
        self.assertIn(
            "Absenzen gespeichert.",
            self._save_absence(year, month, day, "bleibt").get_data(as_text=True),
        )
        self.app.config["TIME_SVC"].set_month_closed(self.user, year, month, True)
        page = self.client.get(f"/absences?year={year}&month={month}")
        text = page.get_data(as_text=True)
        self.assertNotIn("Speichern", text)
        self.assertIn("readonly", text)

        token = self.csrf("/time")
        blocked = self.client.post(
            "/absences/save",
            data={
                "csrf_token": token,
                "year": str(year),
                "month": str(month),
                "date_from": day.isoformat(),
                "date_to": day.isoformat(),
                "hours": "",
                "description": "neu",
            },
            follow_redirects=True,
        )
        self.assertIn("abgeschlossen", blocked.get_data(as_text=True))
        listed = self.app.config["ABSENCE_SVC"].list_for_month(self.user, year, month)
        self.assertEqual(listed[0]["description"], "bleibt")

    def test_closing_the_month_keeps_absences_already_planned_ahead(self) -> None:
        year, month = next_month(self.today.year, self.today.month)
        day = _weekday(year, month)
        self.assertIn(
            "Absenzen gespeichert.",
            self._save_absence(year, month, day, "voraus").get_data(as_text=True),
        )
        error = self.app.config["TIME_SVC"].set_month_closed(
            self.user, self.today.year, self.today.month, True
        )
        self.assertIsNone(error)
        listed = self.app.config["ABSENCE_SVC"].list_for_month(self.user, year, month)
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["description"], "voraus")

        balance = self.app.config["BALANCE_SVC"]
        worked = balance.worked_hours_for_month(self.user.id, year, month, self.chronos)
        self.assertEqual(worked, 8.0)
        after_year, after_month = next_month(year, month)
        carried = balance.carried_balance(self.user, after_year, after_month, self.chronos)
        target = self.app.config["CHRONOS_SVC"].monthly_target(self.chronos, year, month)
        previous = balance.carried_balance(self.user, year, month, self.chronos)
        self.assertEqual(carried, round(previous - target + 8.0, 2))
        # Time entry still cannot open a month that is after today.
        page = self.client.get(f"/time?year={year}&month={month}")
        text = page.get_data(as_text=True)
        self.assertIn(f'name="year" value="{self.today.year}"', text)
        self.assertIn(f'name="month" value="{self.today.month}"', text)

    def test_absence_before_the_start_month_is_rejected(self) -> None:
        self.app.config["USERS"].update_profile(
            self.user.id,
            self.user.username,
            self.user.first_name,
            self.user.last_name,
            start_year=self.today.year,
            start_month=self.today.month,
        )
        self.user = self.app.config["USERS"].get_by_id(1)
        previous = date(self.today.year, self.today.month, 1)
        year, month = previous.year, previous.month
        if month == 1:
            year, month = year - 1, 12
        else:
            month -= 1
        error = self.app.config["ABSENCE_SVC"].save_for_month(
            self.user,
            year,
            month,
            [],
        )
        self.assertEqual(error, "Monat liegt ausserhalb des erlaubten Bereichs")
