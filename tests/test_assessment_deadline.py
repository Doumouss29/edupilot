"""Contrôle strict des échéances d'évaluations et des dépôts étudiants."""
import datetime
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from werkzeug.security import generate_password_hash
from zoneinfo import ZoneInfo

ROOT=Path(__file__).resolve().parents[1]
TEMP=tempfile.TemporaryDirectory()
os.environ['DB_ENGINE']='sqlite'
os.environ['DATABASE_PATH']=str(Path(TEMP.name)/'bootstrap.db')
os.environ['SECRET_KEY']='evaluation-deadline-tests'
sys.path.insert(0,str(ROOT))
import app as project


class AssessmentDeadlineTests(unittest.TestCase):
    def setUp(self):
        project.DB=str(Path(TEMP.name)/(self._testMethodName+'.db'))
        with project.db() as c:
            c.executescript(project.SCHEMA)
            c.execute("ALTER TABLE years ADD COLUMN status TEXT NOT NULL DEFAULT 'active'")
            c.execute("ALTER TABLE classes ADD COLUMN filiere_id INTEGER")
            c.execute("CREATE TABLE IF NOT EXISTS filieres (id INTEGER PRIMARY KEY, school_id INTEGER, name TEXT)")
            c.execute("INSERT INTO schools(id,name,slug) VALUES (1,'École Alpha','alpha')")
            c.execute("INSERT INTO years(id,school_id,label,status) VALUES (1,1,'2026-2027','active')")
            c.execute("INSERT INTO classes(id,school_id,year_id,name) VALUES (1,1,1,'Licence A')")
            password=generate_password_hash('Password12345')
            for uid,role in ((1,'admin'),(2,'enseignant'),(3,'etudiant')):
                c.execute("""INSERT INTO users(id,school_id,name,email,password_hash,role)
                    VALUES (?,?,?,?,?,?)""",
                    (uid,1,'Personne '+str(uid),f'personne{uid}@example.test',password,role))
            c.execute("INSERT INTO courses(id,school_id,class_id,name,code,teacher_id) VALUES (1,1,1,'SIG','SIG',2)")
            c.execute("INSERT INTO enrollments(school_id,student_id,class_id,year_id) VALUES (1,3,1,1)")
        self.client=project.app.test_client()

    def login(self,uid):
        u=project.one('SELECT * FROM users WHERE id=?',(uid,))
        with self.client.session_transaction() as sess:
            sess.clear()
            sess['uid']=uid
            sess['auth_stamp']=project.session_auth_stamp(u)
            sess['csrf']='deadline-csrf'

    def make_assessment(self,due_date='2026-12-15',due_time='14:30'):
        self.login(1)
        with patch.object(project,'notify_event'):
            response=self.client.post('/assessments',data={
                'csrf':'deadline-csrf','course_id':'1','title':'Évaluation SIG',
                'kind':'Devoir','due_date':due_date,'due_time':due_time,
                'coefficient':'1','description':'Travail SIG'})
        return response

    def edit_assessment(self,documents=None,remove_documents=None,uid=1):
        self.login(uid)
        data={'csrf':'deadline-csrf','title':'Évaluation SIG','kind':'Devoir',
              'coefficient':'1','description':'Travail SIG','due_date':'2026-12-15',
              'due_time':'14:30'}
        if documents:
            data['documents']=[(io.BytesIO(raw),name) for raw,name in documents]
        if remove_documents:
            data['remove_documents']=[str(i) for i in remove_documents]
        with patch.object(project,'notify_event'):
            return self.client.post('/assessments/1/edit',data=data,
                                    content_type='multipart/form-data')

    def test_create_with_attachment_visible_to_student(self):
        self.login(1)
        with patch.object(project,'notify_event'):
            response=self.client.post('/assessments',data={
                'csrf':'deadline-csrf','course_id':'1','title':'Évaluation SIG',
                'kind':'Devoir','due_date':'2026-12-15','due_time':'14:30',
                'coefficient':'1','description':'Travail SIG',
                'documents':(io.BytesIO(b'%PDF-1.4\\n%%EOF'),'cours.pdf')},
                content_type='multipart/form-data')
        self.assertEqual(response.status_code,302)
        file=project.one('SELECT id,filename FROM assessment_files')
        self.assertEqual(file['filename'],'cours.pdf')
        self.login(3)
        response=self.client.get(f"/assessments/files/{file['id']}")
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.data,b'%PDF-1.4\\n%%EOF')

    def test_edit_adds_files_without_removing_existing(self):
        self.make_assessment()
        with project.db() as conn:
            conn.execute('INSERT INTO assessment_files(assessment_id,filename,mime,content) VALUES (1,?,?,?)',
                         ('ancien.pdf','application/pdf',b'%PDF-1.4\\nold'))
        response=self.edit_assessment(documents=[(b'%PDF-1.4\\nnew','nouveau.pdf')])
        self.assertEqual(response.status_code,302)
        rows=project.allrows('SELECT filename FROM assessment_files ORDER BY id')
        self.assertEqual([x['filename'] for x in rows],['ancien.pdf','nouveau.pdf'])
        self.login(1)
        page=self.client.get('/assessments/1/edit')
        self.assertEqual(page.status_code,200)
        self.assertIn(b'nouveau.pdf',page.data)

    def test_edit_can_remove_selected_attachment(self):
        self.make_assessment()
        with project.db() as conn:
            conn.execute('INSERT INTO assessment_files(assessment_id,filename,mime,content) VALUES (1,?,?,?)',
                         ('a.pdf','application/pdf',b'%PDF-1.4\\na'))
            conn.execute('INSERT INTO assessment_files(assessment_id,filename,mime,content) VALUES (1,?,?,?)',
                         ('b.pdf','application/pdf',b'%PDF-1.4\\nb'))
        response=self.edit_assessment(remove_documents=[1])
        self.assertEqual(response.status_code,302)
        self.assertEqual([x['filename'] for x in project.allrows(
            'SELECT filename FROM assessment_files ORDER BY id')],['b.pdf'])

    def test_invalid_attachment_does_not_change_assessment(self):
        self.make_assessment()
        response=self.edit_assessment(documents=[(b'not an image','malware.png')])
        self.assertEqual(response.status_code,400)
        self.assertEqual(project.one('SELECT COUNT(*) n FROM assessment_files')['n'],0)
        self.assertEqual(project.one('SELECT title FROM assessments WHERE id=1')['title'],'Évaluation SIG')

    def test_too_many_attachments_rejected_without_data_loss(self):
        self.make_assessment()
        with project.db() as conn:
            for n in range(5):
                conn.execute('INSERT INTO assessment_files(assessment_id,filename,mime,content) VALUES (1,?,?,?)',
                             (f'{n}.pdf','application/pdf',b'%PDF-1.4\\nfile'))
        response=self.edit_assessment(documents=[(b'%PDF-1.4\\nnew','plus.pdf')])
        self.assertEqual(response.status_code,400)
        self.assertEqual(project.one('SELECT COUNT(*) n FROM assessment_files')['n'],5)

    def test_student_cannot_modify_attachments(self):
        self.make_assessment()
        response=self.edit_assessment(documents=[(b'%PDF-1.4\\nnew','nouveau.pdf')],uid=3)
        self.assertEqual(response.status_code,403)
        self.assertEqual(project.one('SELECT COUNT(*) n FROM assessment_files')['n'],0)

    def test_create_saves_date_and_time(self):
        response=self.make_assessment()
        self.assertEqual(response.status_code,302)
        row=project.one('SELECT due_date,due_time FROM assessments WHERE school_id=1')
        self.assertEqual((row['due_date'],row['due_time']),('2026-12-15','14:30'))

    def test_date_requires_time(self):
        response=self.make_assessment(due_time='')
        self.assertEqual(response.status_code,400)
        self.assertEqual(project.one('SELECT COUNT(*) n FROM assessments')['n'],0)

    def test_time_requires_date(self):
        response=self.make_assessment(due_date='')
        self.assertEqual(response.status_code,400)

    def test_reject_invalid_time(self):
        response=self.make_assessment(due_time='25:00')
        self.assertEqual(response.status_code,400)

    def test_exact_minute_closes_submission(self):
        zone=ZoneInfo('Africa/Abidjan')
        before=datetime.datetime(2026,12,15,14,29,59,tzinfo=zone)
        at=datetime.datetime(2026,12,15,14,30,0,tzinfo=zone)
        self.assertFalse(project.assessment_deadline_passed('2026-12-15','14:30',before))
        self.assertTrue(project.assessment_deadline_passed('2026-12-15','14:30',at))

    def test_legacy_date_only_is_inclusive_until_day_end(self):
        zone=ZoneInfo('Africa/Abidjan')
        self.assertFalse(project.assessment_deadline_passed('2026-12-15',None,
            datetime.datetime(2026,12,15,23,59,tzinfo=zone)))
        self.assertTrue(project.assessment_deadline_passed('2026-12-15',None,
            datetime.datetime(2026,12,16,0,0,tzinfo=zone)))

    def test_server_rejects_late_student_upload(self):
        self.make_assessment(due_date='2020-01-01',due_time='10:00')
        self.login(3)
        response=self.client.post('/assessments/1/submit',data={
            'csrf':'deadline-csrf',
            'submission_file':(io.BytesIO(b'%PDF-1.4\n%%EOF'),'devoir.pdf')},
            content_type='multipart/form-data')
        self.assertEqual(response.status_code,403)
        self.assertEqual(project.one('SELECT COUNT(*) n FROM submissions')['n'],0)

    def test_modifying_assessment_updates_deadline(self):
        self.make_assessment()
        self.login(1)
        with patch.object(project,'notify_event'):
            response=self.client.post('/assessments/1/edit',data={
                'csrf':'deadline-csrf','title':'Évaluation SIG','kind':'Devoir',
                'coefficient':'1','description':'Travail SIG',
                'due_date':'2026-12-15','due_time':'16:45'})
        self.assertEqual(response.status_code,302)
        self.assertEqual(project.one('SELECT due_time FROM assessments WHERE id=1')['due_time'],'16:45')

if __name__=='__main__':
    unittest.main()
