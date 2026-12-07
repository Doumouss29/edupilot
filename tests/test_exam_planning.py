"""Exam scheduling: tenant isolation, calendar visibility and conflict checks."""
import os
import sys
import tempfile
from contextlib import contextmanager
import unittest
from pathlib import Path
from unittest.mock import patch
from werkzeug.security import generate_password_hash

ROOT=Path(__file__).resolve().parents[1]
TEMP=tempfile.TemporaryDirectory()
os.environ['DB_ENGINE']='sqlite'
os.environ['DATABASE_PATH']=str(Path(TEMP.name)/'bootstrap.db')
os.environ['SECRET_KEY']='exam-planning-test'
sys.path.insert(0,str(ROOT))
import app as project


class ExamPlanningTests(unittest.TestCase):
    def setUp(self):
        project.DB=str(Path(TEMP.name)/(self._testMethodName+'.db'))
        with project.db() as c:
            c.executescript(project.SCHEMA)
            # Ces colonnes et la file de livraison sont ajoutées par les migrations
            # de démarrage en production, mais pas par le SCHEMA SQLite minimal.
            c.execute("ALTER TABLE lessons ADD COLUMN hidden_from_planning INTEGER NOT NULL DEFAULT 0")
            c.execute("ALTER TABLE lessons ADD COLUMN series_id TEXT")
            c.execute("ALTER TABLE years ADD COLUMN status TEXT NOT NULL DEFAULT 'active'")
            c.execute("ALTER TABLE classes ADD COLUMN filiere_id INTEGER")
            c.execute("ALTER TABLE classes ADD COLUMN video_url TEXT")
            c.execute("""CREATE TABLE IF NOT EXISTS filieres (
                id INTEGER PRIMARY KEY,
                school_id INTEGER NOT NULL,
                name TEXT NOT NULL
            )""")
            c.execute("""CREATE TABLE notification_delivery_queue (
                id INTEGER PRIMARY KEY,school_id INTEGER,user_id INTEGER,
                channel TEXT,address TEXT,subject TEXT,message TEXT,href TEXT,
                status TEXT NOT NULL DEFAULT 'pending',attempts INTEGER NOT NULL DEFAULT 0,
                claimed_at INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                html_content TEXT)""")
            c.execute("INSERT INTO schools(id,name,slug) VALUES (1,'École Alpha','alpha'),(2,'École Beta','beta')")
            c.execute("INSERT INTO years(id,school_id,label) VALUES (1,1,'2026-2027'),(2,2,'2026-2027')")
            c.execute("INSERT INTO classes(id,school_id,year_id,name) VALUES (1,1,1,'Licence 3'),(2,2,2,'Master 2')")
            password=generate_password_hash('Password12345')
            for uid,sid,role in ((1,1,'admin'),(2,1,'enseignant'),(3,1,'etudiant'),(4,2,'etudiant'),(5,2,'admin')):
                c.execute("""INSERT INTO users(id,school_id,name,email,password_hash,role)
                    VALUES (?,?,?,?,?,?)""",
                    (uid,sid,'Personne '+str(uid),f'personne{uid}@example.test',password,role))
            c.execute("INSERT INTO courses(id,school_id,class_id,name,code,teacher_id) VALUES (1,1,1,'SIG','SIG',2)")
            c.execute("INSERT INTO enrollments(school_id,student_id,class_id,year_id) VALUES (1,3,1,1),(2,4,2,2)")
        self.client=project.app.test_client()

    def login(self,uid):
        u=project.one('SELECT * FROM users WHERE id=?',(uid,))
        with self.client.session_transaction() as sess:
            sess.clear()
            sess['uid']=uid
            sess['auth_stamp']=project.session_auth_stamp(u)
            sess['csrf']='exam-csrf'

    def create_exam(self):
        return self.client.post('/planning/exams',data={
            'csrf':'exam-csrf','course_id':'1','title':'Examen final de SIG',
            'exam_date':'2026-12-15','start_time':'09:00','duration_hours':'2',
            'planning_timezone':'Africa/Abidjan','room':'Salle 12',
            'instructions':'Calculatrice autorisée.'})

    def test_create_and_visibility_for_teacher_and_student(self):
        self.login(1)
        with patch.object(project,'notify',return_value=None) as sender:
            response=self.create_exam()
        self.assertEqual(response.status_code,302)
        exam=project.one('SELECT * FROM planning_exams WHERE school_id=1')
        self.assertEqual(exam['title'],'Examen final de SIG')
        self.assertEqual(sender.call_count,1)
        self.assertEqual(set(sender.call_args.args[0]),{2,3})
        self.assertEqual(sender.call_args.kwargs['defer_external'],True)
        for uid in (2,3):
            self.login(uid)
            events=self.client.get('/api/planning').get_json()
            self.assertEqual(len(events),1)
            self.assertEqual(events[0]['extendedProps']['eventKind'],'exam')
        self.login(4)
        self.assertEqual(self.client.get('/api/planning').get_json(),[])


    def test_creation_uses_postgres_adapter_lastrowid(self):
        """PostgreSQL adapter consumes RETURNING once and supplies lastrowid."""
        self.login(1)
        real_db=project.db
        @contextmanager
        def simulated_postgres_db():
            with real_db() as conn:
                class ConnectionProxy:
                    def execute(self,statement,args=()):
                        if 'INSERT INTO planning_exams' not in statement:
                            return conn.execute(statement,args)
                        self_statement=statement.strip()
                        # Mimic postgres_rehearsal.CompatConnection.execute:
                        # add RETURNING and consume the row internally.
                        assert 'RETURNING' not in self_statement.upper()
                        cursor=conn.execute(self_statement+' RETURNING id',args)
                        created=cursor.fetchone()
                        class CursorProxy:
                            lastrowid=created['id']
                            def fetchone(self):
                                raise AssertionError('RETURNING id ne doit pas être relu')
                        return CursorProxy()
                    def __getattr__(self,key):
                        return getattr(conn,key)
                yield ConnectionProxy()
        with patch.object(project,'db',simulated_postgres_db), patch.object(project,'notify') as sender:
            response=self.create_exam()
        self.assertEqual(response.status_code,302)
        self.assertEqual(sender.call_count,1)
        self.assertIsNotNone(project.one('SELECT id FROM planning_exams WHERE school_id=1'))

    def test_create_notifies_students_and_teacher_once(self):
        self.login(1)
        response=self.create_exam()
        self.assertEqual(response.status_code,302)
        recipients=project.allrows('SELECT user_id,href FROM notifications ORDER BY user_id')
        self.assertEqual([r['user_id'] for r in recipients],[2,3])
        self.assertTrue(all(r['href']=='/planning?week=2026-12-14' for r in recipients))
        emails=project.allrows("""SELECT user_id,status FROM notification_delivery_queue
            WHERE channel='email' ORDER BY user_id""")
        self.assertEqual([r['user_id'] for r in emails],[2,3])
        self.assertTrue(all(r['status']=='pending' for r in emails))
        pushes=project.allrows("""SELECT user_id FROM notification_delivery_queue
            WHERE channel='push' ORDER BY user_id""")
        self.assertEqual([r['user_id'] for r in pushes],[2,3])

    def test_reject_overlapping_exam_without_duplicate_notifications(self):
        self.login(1)
        with patch.object(project,'notify',return_value=None) as sender:
            self.assertEqual(self.create_exam().status_code,302)
            self.assertEqual(self.create_exam().status_code,302)
        self.assertEqual(project.one('SELECT COUNT(*) n FROM planning_exams')['n'],1)
        self.assertEqual(sender.call_count,1)

    def test_student_cannot_create_exam(self):
        self.login(3)
        response=self.create_exam()
        self.assertEqual(response.status_code,403)
        self.assertEqual(project.one('SELECT COUNT(*) n FROM planning_exams')['n'],0)

    def test_reject_exam_overlapping_existing_lesson(self):
        with project.db() as c:
            c.execute("""INSERT INTO lessons
                (school_id,course_id,teacher_id,starts_at,ends_at)
                VALUES (1,1,2,'2026-12-15T08:00','2026-12-15T10:00')""")
        self.login(1)
        response=self.create_exam()
        self.assertEqual(response.status_code,302)
        self.assertEqual(project.one('SELECT COUNT(*) n FROM planning_exams')['n'],0)

    def test_other_school_cannot_delete_exam(self):
        self.login(1)
        with patch.object(project,'notify',return_value=None):
            self.create_exam()
        self.login(5)
        self.assertEqual(self.client.post('/planning/exams/1/delete',data={'csrf':'exam-csrf'}).status_code,404)
        self.assertEqual(project.one('SELECT COUNT(*) n FROM planning_exams')['n'],1)


if __name__=='__main__':
    unittest.main()
