"""Private pilot contract using synthetic inputs only."""
import base64
import http.client
import json
import re
import threading
import unittest

from career_market_intelligence.interfaces.pilot import PilotError, analyze, rules, server
from test_pdf import synthetic_pdf


def sample_input():
    def doc(text, title=""):
        return dict(ext=".txt", data=base64.b64encode(text.encode()).decode(), title=title)

    def job(title, action, requirements, mode):
        return doc(f"{title}\nОбязанности:\n{action}.\nОбязательные требования:\n{requirements}\nФормат работы: {mode}", title)

    return dict(consent=True, role="QA Engineer", years=3, modes=["remote"],
                resume=doc("Инженер QA, 3 года опыта.\nОпыт работы:\nРазрабатывал автотесты на Python и Pytest. Проверял данные с помощью SQL."),
                jobs=[job("QA · платежи", "Разрабатывать автотесты", "Требуется Python.\nТребуется SQL.", "удалённо"),
                      job("QA · доставка", "Проводить регрессионное тестирование", "Требуется Java.\nТребуется Selenium.", "офис"),
                      job("DevOps · инфраструктура", "Администрировать серверы Linux", "Требуется Linux.", "гибрид")])


class PilotTests(unittest.TestCase):
    def test_ranking_and_duplicate(self):
        data = sample_input()
        data["jobs"].append(data["jobs"][0])
        result = analyze(data, rules())
        self.assertEqual((result["total"], result["matched"], result["duplicates"]), (3, 2, 1))
        self.assertEqual(result["order"], ["QA · платежи", "QA · доставка"])
        self.assertEqual(result["skills"], ["pytest", "python", "sql"])
        self.assertEqual(result["skipped"][0]["title"], "DevOps · инфраструктура")

    def test_pdf_and_escaped_title(self):
        data = sample_input()
        pdf = synthetic_pdf([["Responsibilities:", "Write automated tests.", "Requirements:", "Python required."]])
        data["jobs"] = [dict(ext=".pdf", title="<script>alert(1)</script>", data=base64.b64encode(pdf).decode())]
        result = analyze(data, rules())
        self.assertEqual(result["matched"], 1)
        self.assertNotIn("<script>", result["html"])
        self.assertIn("&lt;script&gt;", result["html"])

    def test_reject_invalid(self):
        for change in (dict(consent=False), dict(years=-1), dict(role="unknown"),
                       dict(jobs=[]), dict(jobs=sample_input()["jobs"]*7), dict(resume={"ext":"../file"})):
            with self.subTest(field=next(iter(change))), self.assertRaises(PilotError):
                analyze(dict(sample_input(), **change), rules())

    def test_local_session(self):
        with server(rules()) as app:
            thread = threading.Thread(target=app.serve_forever, daemon=True)
            thread.start()
            try:
                def request(path, headers=None, data=None):
                    conn = http.client.HTTPConnection(app.host, timeout=15)
                    try:
                        conn.request("GET" if path == "/" else "POST", path,
                                     json.dumps(data or {}) if path != "/" else None, headers or {})
                        response = conn.getresponse()
                        return response.status, response.read().decode()
                    finally:
                        conn.close()

                self.assertEqual(request("/", {"Host":"example.invalid"})[0], 404)
                status, page = request("/")
                self.assertEqual(status, 200)
                key = re.search(r'<script nonce="([^"]+)"', page)[1]
                headers = {"Content-Type":"application/json", "X-CMI":key, "Origin":"http://"+app.host}
                for field in headers:
                    self.assertEqual(request("/run", {**headers, field:"invalid"})[0], 403)
                self.assertEqual(request("/run", headers, {"consent":False})[0], 400)
                self.assertNotIn("/demo", page)
                self.assertEqual(request("/demo",headers)[0],403)
                self.assertEqual(request("/market",headers,{"role":"QA Engineer"})[0],400)
                for path, data in [("/run", sample_input())]:
                    status, payload = request(path, headers, data)
                    self.assertEqual(status, 200)
                    self.assertEqual(json.loads(payload)["matched"], 2)
                self.assertEqual(request("/stop", headers)[0], 200)
                self.assertTrue(app.finished)
            finally:
                app.shutdown()
                thread.join()
