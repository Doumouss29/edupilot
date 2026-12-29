"""Non-régression : le calendrier doit montrer les mêmes séances à Abidjan et au Canada."""
import pathlib
import re
import unittest

TEMPLATE=(pathlib.Path(__file__).resolve().parents[1]/'templates'/'planning.html').read_text(encoding='utf-8')

class CalendarTimeZoneTests(unittest.TestCase):
    def test_calendar_has_school_timezone_not_browser_timezone(self):
        # Abidjan is UTC+0 without DST; all users see the same wall time.
        self.assertIn("timeZone:'UTC'",TEMPLATE)
        self.assertIn("Côte d’Ivoire (Abidjan, UTC+0)",TEMPLATE)
        self.assertNotIn("Horaires affichés selon votre appareil",TEMPLATE)

    def test_early_and_late_courses_are_not_hidden(self):
        self.assertIn("slotMinTime:'00:00:00'",TEMPLATE)
        self.assertIn("slotMaxTime:'24:00:00'",TEMPLATE)

    def test_week_link_accepts_year_2027(self):
        self.assertIn(r"/^\d{4}-\d{2}-\d{2}$/",TEMPLATE)
        self.assertNotIn(r"/^\\d{4}-\\d{2}-\\d{2}$/",TEMPLATE)
        self.assertRegex('2027-01-04',r'^\d{4}-\d{2}-\d{2}$')

if __name__=='__main__':
    unittest.main()
