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

    def test_calendar_starts_at_seven_and_keeps_daytime_range(self):
        self.assertIn("slotMinTime:'07:00:00'",TEMPLATE)
        self.assertIn("slotMaxTime:'21:00:00'",TEMPLATE)

    def test_planning_input_is_fixed_to_abidjan(self):
        self.assertIn('value="Africa/Abidjan">Abidjan (UTC+0)</option>',TEMPLATE)
        self.assertNotIn('value="Europe/Paris">Paris (heure locale, été/hiver)</option>',TEMPLATE)
        self.assertIn('Toutes les dates et heures de planification sont saisies et enregistrées selon l’heure de Côte d’Ivoire',TEMPLATE)

    def test_week_link_accepts_year_2027(self):
        self.assertIn(r"/^\d{4}-\d{2}-\d{2}$/",TEMPLATE)
        self.assertNotIn(r"/^\\d{4}-\\d{2}-\\d{2}$/",TEMPLATE)
        self.assertRegex('2027-01-04',r'^\d{4}-\d{2}-\d{2}$')

if __name__=='__main__':
    unittest.main()
