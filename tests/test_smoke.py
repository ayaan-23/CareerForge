import io
import re
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from docx import Document
from werkzeug.datastructures import MultiDict

from app import app, get_resume_model
from sentence_transformers import util


def csrf(response):
    match = re.search(rb'name="csrf_token"\s+value="([^"]+)"', response.data)
    if match is None:
        raise AssertionError("Page did not include a CSRF token")
    return match[1].decode()


class SmokeTest(unittest.TestCase):
    def test_resume_analysis_and_pdf(self):
        client = app.test_client()
        resume = Document()
        for line in (
            "Resume Test", "resume@example.com", "+91 98765 43210",
            "Education", "B.E. in Computer Science", "Technical Skills",
            "Python", "Projects", "Built an application in Python.",
        ):
            resume.add_paragraph(line)
        upload = io.BytesIO()
        resume.save(upload)
        upload.seek(0)
        result = client.post("/analyze", data={
            "csrf_token": csrf(client.get("/")),
            "resume": (upload, "sample.docx"),
            "job_description": "Junior developer with Python and SQL skills",
        })
        self.assertEqual(result.status_code, 200)
        self.assertIn(b"3 of 3 checks passed", result.data)
        self.assertIn(b"1 of 2 detected job skills matched (50.0%)", result.data)
        link = re.search(rb'href="([^"]+_report\.pdf)"', result.data)
        self.assertIsNotNone(link)
        report = client.get(link[1].decode())
        try:
            self.assertEqual(report.status_code, 200)
            self.assertTrue(report.data.startswith(b"%PDF"))
        finally:
            report.close()

    def test_semantic_model_prefers_related_text(self):
        vectors = get_resume_model().encode([
            "Built Python scripts and wrote SQL queries to analyze customer data.",
            "Develop Python tools and query databases with SQL for data analysis.",
            "Plant roses in a sunny spot and water the garden regularly.",
        ], convert_to_tensor=True)
        related = util.pytorch_cos_sim(vectors[0], vectors[1]).item()
        unrelated = util.pytorch_cos_sim(vectors[0], vectors[2]).item()
        self.assertGreater(related, unrelated)

    def test_student_and_recruiter_workflow(self):
        student, recruiter = app.test_client(), app.test_client()

        def submit(client, page, data, target=None):
            fields = MultiDict(data)
            fields.add("csrf_token", csrf(client.get(page)))
            return client.post(target or page, data=fields)

        for client, role in ((student, "student"), (recruiter, "recruiter")):
            credentials = {"email": f"{role}@example.com", "password": "local-test-only"}
            registered = submit(client, "/career/register", {**credentials, "name": role, "role": role})
            self.assertEqual(registered.status_code, 302)
            other = "student" if role == "recruiter" else "recruiter"
            self.assertEqual(submit(client, f"/career/login/{other}", credentials).status_code, 401)
            self.assertEqual(submit(client, f"/career/login/{role}", credentials).status_code, 302)

        profile = {"education": "B.E.", "skills": "Python", "projects": "Demo", "certifications": ""}
        self.assertEqual(submit(student, "/career/profile", profile).status_code, 302)
        job = {"title": "Python Developer", "company": "Sample", "description": "Build APIs",
               "qualifications": "B.E.", "skills": "Python, SQL"}
        self.assertEqual(submit(recruiter, "/career/jobs/new", job).status_code, 302)
        edited = {**job, "description": "Build and test APIs"}
        self.assertEqual(submit(recruiter, "/career/jobs/1/edit", edited).status_code, 302)
        search_page = student.get("/career/dashboard?q=sample")
        self.assertIn(b"Build and test APIs", search_page.data)
        self.assertIn(b"50.0% skill match", search_page.data)
        self.assertIn(b"No jobs match", student.get("/career/dashboard?q=notpresent").data)
        self.assertEqual(student.get("/career/jobs/1/resume").status_code, 200)
        self.assertEqual(submit(student, "/career/dashboard", {}, "/career/jobs/1/apply").status_code, 302)
        review = "/career/jobs/1/applicants"
        self.assertIn(b"student@example.com", recruiter.get(review).data)
        self.assertEqual(student.get(review).status_code, 403)
        self.assertIn(b"student@example.com", recruiter.get(review, query_string={
            "qualification": "b.e.", "skills": "python", "min_match": 50,
        }).data)
        for filters in ({"qualification": "PhD"}, {"skills": "Python, SQL"},
                        {"min_match": 51}, {"shared_badge": "1"}):
            self.assertIn(b"No applications match", recruiter.get(review, query_string=filters).data)
        self.assertEqual(recruiter.get(review + "?min_match=101").status_code, 400)
        badge_route = "/career/jobs/1/application/badge"
        self.assertNotIn(b"Share interview badge", student.get("/career/dashboard").data)
        self.assertEqual(submit(student, "/career/dashboard", {"action": "share"}, badge_route).status_code, 302)
        self.assertNotIn(b"Interview Ready", recruiter.get(review).data)

        attempt = submit(student, "/career/dashboard", {}, "/career/jobs/1/practice")
        self.assertEqual(attempt.status_code, 302)
        page = student.get(attempt.location)
        question_count = page.data.count(b'name="answer"')
        self.assertGreater(question_count, 0)
        answers = [("answer", "Private answer text")] * question_count
        with patch("career.evaluate_answer", return_value={"score": 75, "feedback": []}):
            self.assertEqual(submit(student, attempt.location, answers).status_code, 302)
        self.assertIn(b"Interview Ready", student.get("/career/practice").data)
        self.assertIn(b"Share interview badge", student.get("/career/dashboard").data)
        self.assertEqual(submit(student, "/career/dashboard", {"action": "share"}, badge_route).status_code, 302)
        shared = recruiter.get(review).data
        self.assertIn(b"Interview Ready", shared)
        self.assertIn(b"student@example.com", recruiter.get(review + "?shared_badge=1").data)
        self.assertNotIn(b"Private answer text", shared)
        self.assertEqual(submit(student, "/career/dashboard", {"action": "remove"}, badge_route).status_code, 302)
        self.assertNotIn(b"Interview Ready", recruiter.get(review).data)
        self.assertEqual(submit(recruiter, review, {}, review + "/1/shortlist").status_code, 302)
        self.assertEqual(submit(recruiter, "/career/dashboard", {}, "/career/jobs/1/close").status_code, 302)
        self.assertNotIn(b"Python Developer", student.get("/career/dashboard").data)
        tracked = student.get("/career/dashboard?view=applications")
        self.assertIn(b"Shortlisted", tracked.data)
        self.assertIn(b"Closed to new applications", tracked.data)
        self.assertIn(b"Python Developer", student.get("/career/dashboard?view=applications&status=Shortlisted").data)
        self.assertIn(b"No applications with this status", student.get("/career/dashboard?view=applications&status=Submitted").data)
        reopen = "/career/jobs/1/reopen"
        self.assertEqual(submit(student, "/career/dashboard", {}, reopen).status_code, 403)
        self.assertEqual(submit(recruiter, "/career/dashboard", {}, reopen).status_code, 302)
        self.assertIn(b"50.0% skill match", student.get("/career/dashboard?q=sample").data)
        self.assertIn(b"Shortlisted", student.get("/career/dashboard?view=applications").data)


def setUpModule():
    global temp, original_db
    temp = TemporaryDirectory()
    original_db = app.config["CAREER_DATABASE"]
    import sqlite3
    from contextlib import closing
    from career import SCHEMA

    app.config["CAREER_DATABASE"] = Path(temp.name) / "test.sqlite3"
    with closing(sqlite3.connect(app.config["CAREER_DATABASE"])) as database:
        database.executescript(SCHEMA)


def tearDownModule():
    app.config["CAREER_DATABASE"] = original_db
    temp.cleanup()
