"""Contact public sur la page EduPilot : accès, validation et anti-spam."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
TEMP=tempfile.TemporaryDirectory()
os.environ['DB_ENGINE']='sqlite'
os.environ['DATABASE_PATH']=str(Path(TEMP.name)/'contact-bootstrap.db')
os.environ['SECRET_KEY']='edupilot-contact-tests'
sys.path.insert(0,str(ROOT))
import app as project


class PublicContactTests(unittest.TestCase):
    def setUp(self):
        project.DB=str(Path(TEMP.name)/(self._testMethodName+'.db'))
        with project.db() as conn:
            conn.executescript(project.SCHEMA)
            conn.execute("CREATE TABLE IF NOT EXISTS platform_branding (id INTEGER PRIMARY KEY)")
            conn.execute("""CREATE TABLE IF NOT EXISTS public_contact_rate_limits(
                key_hash TEXT PRIMARY KEY, attempts INTEGER NOT NULL DEFAULT 0,
                window_start BIGINT NOT NULL DEFAULT 0
            )""")
            conn.execute("INSERT INTO settings(key,value) VALUES ('support_phone','+2250711124359')")
        self.client=project.app.test_client()
        self.client.get('/login')
        with self.client.session_transaction() as sess:
            self.csrf=sess['csrf']

    def form(self,**changes):
        data={'csrf':self.csrf,'contact_name':'Direction pédagogique',
              'contact_email':'direction@example.ci',
              'contact_phone':'+225 01 02 03 04 05',
              'contact_topic':'Demande de démonstration',
              'contact_message':'Bonjour, nous souhaitons organiser une démonstration.'}
        data.update(changes)
        return data

    def test_login_has_contact_actions_and_whatsapp(self):
        response=self.client.get('/login')
        self.assertEqual(response.status_code,200)
        page=response.get_data(as_text=True)
        self.assertIn('id="contact-open"',page)
        self.assertIn('id="public-contact-form"',page)
        self.assertIn('https://wa.me/2250711124359',page)

    def test_valid_contact_accepted_by_brevo(self):
        with patch.dict(os.environ,{'EDUPILOT_CONTACT_EMAIL':'commercial@example.ci'}), \
             patch.object(project,'send_brevo_email',return_value=True) as send:
            response=self.client.post('/contact',data=self.form())
        self.assertEqual(response.status_code,302)
        self.assertIn('/login',response.location)
        send.assert_called_once()
        args=send.call_args.args
        self.assertEqual(args[0],'commercial@example.ci')
        self.assertIn('Demande de démonstration',args[1])
        self.assertIn('direction@example.ci',args[2])
        self.assertIn('\n',args[2])

    def test_no_false_success_when_delivery_fails(self):
        with patch.dict(os.environ,{'EDUPILOT_CONTACT_EMAIL':'commercial@example.ci'}), \
             patch.object(project,'send_brevo_email',return_value=False):
            response=self.client.post('/contact',data=self.form())
        self.assertEqual(response.status_code,302)
        self.assertIn('contact=1',response.location)

    def test_reject_invalid_email_without_sending(self):
        with patch.object(project,'send_brevo_email') as send:
            response=self.client.post('/contact',
                data=self.form(contact_email='not-an-email'))
        self.assertEqual(response.status_code,302)
        send.assert_not_called()

    def test_reject_no_csrf(self):
        response=self.client.post('/contact',data=self.form(csrf='invalid'))
        self.assertEqual(response.status_code,400)

    def test_honeypot_prevents_sending(self):
        with patch.object(project,'send_brevo_email') as send:
            response=self.client.post('/contact',data=self.form(website='spam.test'))
        self.assertEqual(response.status_code,302)
        send.assert_not_called()

    def test_rate_limit_blocks_fifth_submission(self):
        with patch.dict(os.environ,{'EDUPILOT_CONTACT_EMAIL':'commercial@example.ci'}), \
             patch.object(project,'send_brevo_email',return_value=True) as send:
            responses=[self.client.post('/contact',data=self.form()) for _ in range(5)]
        self.assertEqual([r.status_code for r in responses],[302,302,302,302,429])
        self.assertEqual(send.call_count,4)


if __name__=='__main__':
    unittest.main()
