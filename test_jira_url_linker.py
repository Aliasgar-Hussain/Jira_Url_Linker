import base64
import io
import importlib.util
import json
import sys
import threading
import unittest
import zipfile
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location("jira_url_linker", Path(__file__).with_name("jira_url_linker.py"))
APP = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(APP)
CSV = "ID,Name,URL\n123,Example,https://example.org/cases/123\n"
EXAMPLE_URL = "https://example.org/cases/123"


def xlsx_source():
    workbook = io.BytesIO()
    files = {
        "xl/workbook.xml": ('<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                            '<sheets><sheet name="Tests" sheetId="1" r:id="rId1"/></sheets></workbook>'),
        "xl/_rels/workbook.xml.rels": ('<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                                        '<Relationship Id="rId1" Target="worksheets/sheet1.xml" '
                                        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet"/>'
                                        '</Relationships>'),
        "xl/worksheets/sheet1.xml": ('<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                                     '<sheetData><row r="1">'
                                     '<c r="A1" t="inlineStr"><is><t>ID</t></is></c>'
                                     '<c r="B1" t="inlineStr"><is><t>Name</t></is></c>'
                                     '<c r="C1" t="inlineStr"><is><t>URL</t></is></c>'
                                     '</row><row r="2"><c r="A2"><v>123</v></c>'
                                     '<c r="B2" t="inlineStr"><is><t>Example</t></is></c>'
                                     f'<c r="C2" t="inlineStr"><is><t>{EXAMPLE_URL}</t></is></c>'
                                     '</row></sheetData></worksheet>'),
    }
    with zipfile.ZipFile(workbook, "w", zipfile.ZIP_DEFLATED) as archive:
        for path, content in files.items():
            archive.writestr(path, content)
    return base64.b64encode(workbook.getvalue()).decode("ascii")


class WebAppTests(unittest.TestCase):
    def setUp(self):
        self.server = APP.LinkerServer(("127.0.0.1", 0))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def post(self, path, body, origin=True, token=True):
        connection = HTTPConnection("127.0.0.1", self.server.server_port)
        headers = {"Content-Type": "application/json"}
        if origin:
            headers["Origin"] = f"http://127.0.0.1:{self.server.server_port}"
        if token:
            headers["X-Request-Token"] = self.server.csrf
        connection.request("POST", path, json.dumps(body), headers)
        response = connection.getresponse()
        result = response.status, json.loads(response.read())
        connection.close()
        return result

    def test_preview_and_confirmation(self):
        with patch.object(APP.subprocess, "run") as run:
            status, result = self.post("/api/preview", {"jira_url": "https://jira.example.com/browse/TEST-123", "csv": CSV})
            self.assertEqual(status, 200)
            self.assertEqual(result["issue_key"], "TEST-123")
            self.assertEqual(result["links"][0]["id"], "123")
            self.assertEqual(self.post("/api/apply", {"confirm": "WRONG", "preview_id": result["preview_id"]})[0], 400)
            run.assert_not_called()

    def test_cross_origin_and_missing_token_are_rejected(self):
        self.assertEqual(self.post("/api/preview", {}, origin=False)[0], 403)
        self.assertEqual(self.post("/api/preview", {}, token=False)[0], 403)

    def test_preview_preserves_jira_context_path(self):
        status, result = self.post("/api/preview", {
            "jira_url": "https://jira.example.com/tracker08/browse/TEST-123", "csv": CSV,
        })
        self.assertEqual(status, 200)
        self.assertEqual(result["target"], "https://jira.example.com/tracker08/browse/TEST-123")

    def test_preview_accepts_xlsx_source(self):
        status, result = self.post("/api/preview", {
            "jira_url": "https://jira.example.com/browse/TEST-123",
            "source_name": "Links_URL.xlsx", "source_content": xlsx_source(), "encoding": "base64",
        })
        self.assertEqual(status, 200)
        self.assertEqual(result["links"][0]["id"], "123")
        self.assertEqual(result["links"][0]["name"], "Example")

    def test_preview_accepts_tsv_source(self):
        source = f"ID\tName\tURL\n123\tExample\t{EXAMPLE_URL}\n"
        status, result = self.post("/api/preview", {
            "jira_url": "https://jira.example.com/browse/TEST-123",
            "source_name": "Links_URL.tsv", "source_content": source, "encoding": "text",
        })
        self.assertEqual(status, 200)
        self.assertEqual(result["links"][0]["url"], EXAMPLE_URL)

    def test_preview_preserves_arbitrary_http_url(self):
        destination = "http://example.org/docs/page?q=one#details"
        source = f"ID,Name,URL\n456,External document,{destination}\n"
        status, result = self.post("/api/preview", {
            "jira_url": "https://jira.example.com/browse/TEST-123", "csv": source,
        })
        self.assertEqual(status, 200)
        self.assertEqual(result["links"][0]["url"], destination)

    def test_preview_rejects_non_web_url(self):
        source = "ID,Name,URL\n456,Unsafe,javascript:alert(1)\n"
        status, result = self.post("/api/preview", {
            "jira_url": "https://jira.example.com/browse/TEST-123", "csv": source,
        })
        self.assertEqual(status, 400)
        self.assertIn("absolute HTTP or HTTPS URL", result["error"])

    def test_confirmed_apply_uses_jira_skill_and_clears_preview(self):
        _, preview = self.post("/api/preview", {"jira_url": "https://jira.example.com/browse/TEST-123", "csv": CSV})
        with patch.object(APP.shutil, "which", return_value=None), patch.object(APP.subprocess, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stderr = "Verified: 123\n"
            status, result = self.post("/api/apply", {"confirm": "TEST-123", "preview_id": preview["preview_id"]})
            self.assertEqual(status, 200)
            self.assertEqual(result["verified"], ["123"])
            self.assertEqual(run.call_args.kwargs["input"], "TEST-123\n")
            self.assertEqual(run.call_args.args[0][:3], [sys.executable, "-m", "uv"])
            self.assertIn(str(APP.CLI), run.call_args.args[0])
            self.assertEqual(self.post("/api/apply", {"confirm": "TEST-123", "preview_id": preview["preview_id"]})[0], 400)

    def test_replaced_preview_cannot_be_submitted(self):
        data = {"jira_url": "https://jira.example.com/browse/TEST-123", "csv": CSV}
        _, first = self.post("/api/preview", data)
        self.post("/api/preview", {**data, "csv": CSV.replace("123,Example", "124,Different")})
        with patch.object(APP.subprocess, "run") as run:
            self.assertEqual(self.post("/api/apply", {"confirm": "TEST-123", "preview_id": first["preview_id"]})[0], 400)
            run.assert_not_called()

    def test_bad_csv_does_not_create_preview(self):
        with patch.object(APP.subprocess, "run") as run:
            status, result = self.post("/api/preview", {"jira_url": "https://jira.example.com/browse/TEST-123", "csv": "not,a,testcase\n"})
            self.assertEqual(status, 400)
            self.assertIn("ID, Name, and URL", result["error"])
            self.assertIsNone(self.server.preview)
            run.assert_not_called()

    def test_failed_apply_reports_uncertain_status(self):
        _, preview = self.post("/api/preview", {"jira_url": "https://jira.example.com/browse/TEST-123", "csv": CSV})
        with patch.object(APP.subprocess, "run") as run:
            run.return_value.returncode = 1
            run.return_value.stderr = "Verified: 123\nError: failure\n"
            status, result = self.post("/api/apply", {"confirm": "TEST-123", "preview_id": preview["preview_id"]})
            self.assertEqual(status, 502)
            self.assertEqual(result["verified"], ["123"])
            self.assertIn("check Jira", result["error"])

    def test_configuration_error_is_explained_without_exposing_stderr(self):
        _, preview = self.post("/api/preview", {"jira_url": "https://jira.example.com/browse/TEST-123", "csv": CSV})
        with patch.object(APP.subprocess, "run") as run:
            run.return_value.returncode = 1
            run.return_value.stderr = ("Error: Configuration errors:\n"
                                       "Missing required variable: JIRA_URL\n"
                                       "Missing authentication credentials\n"
                                       "sensitive-output-must-not-be-exposed\n")
            status, result = self.post("/api/apply", {"confirm": "TEST-123", "preview_id": preview["preview_id"]})
            self.assertEqual(status, 502)
            self.assertIn("Jira server is not configured", result["error"])
            self.assertIn("Jira authentication is not configured", result["error"])
            self.assertIn("check Jira before retrying", result["error"])
            self.assertNotIn("sensitive-output-must-not-be-exposed", result["error"])

    def test_failure_diagnostic_recognizes_server_mismatch_and_authentication(self):
        self.assertIn("context path", APP.failure_diagnostic("The supplied Jira URL does not match the configured Jira server"))
        self.assertIn("authentication failed", APP.failure_diagnostic("Not authenticated at example"))


if __name__ == "__main__":
    unittest.main()
