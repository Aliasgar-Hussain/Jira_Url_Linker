#!/usr/bin/env python3
"""Local web interface for creating named URL links on Jira issues."""

import argparse
import base64
import csv
import importlib.util
import io
import json
import posixpath
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import xml.etree.ElementTree as ET
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


ROOT = Path(__file__).resolve().parent
CLI = ROOT / ".github/skills/jira/scripts/utility/jira-url-links.py"
PAGE = Path(__file__).with_suffix(".html")
SPEC = importlib.util.spec_from_file_location("jira_url_links", CLI)
LINKER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(LINKER)
MAX_BODY = 10 * 1024 * 1024
MAX_XLSX_UNCOMPRESSED = 64 * 1024 * 1024


def jira_cli_command():
    # Use the same interpreter as the web app to avoid runtime dependency fetches.
    return [sys.executable, str(CLI)]


def records_from_rows(rows):
    required = {"ID", "Name", "URL"}
    for header_index, row in enumerate(rows):
        headers = [str(value or "").strip() for value in row]
        if required.issubset(headers):
            if len(headers) != len(set(headers)):
                raise ValueError("Source headers must be unique.")
            indexes = {name: headers.index(name) for name in required}
            records = []
            for values in rows[header_index + 1:]:
                if not any(str(value or "").strip() for value in values):
                    continue
                records.append({name: values[index] if index < len(values) else ""
                                for name, index in indexes.items()})
            return records
    raise ValueError("Source must contain ID, Name, and URL columns.")


def records_to_csv(records):
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=("ID", "Name", "URL"), lineterminator="\n")
    writer.writeheader()
    writer.writerows(records)
    return output.getvalue()


def xlsx_rows(content):
    main_ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    document_rel_ns = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
    package_rel_ns = "{http://schemas.openxmlformats.org/package/2006/relationships}"
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as workbook:
            entries = workbook.infolist()
            if len(entries) > 2000 or sum(entry.file_size for entry in entries) > MAX_XLSX_UNCOMPRESSED:
                raise ValueError("The XLSX file is too large to process.")
            workbook_xml = ET.fromstring(workbook.read("xl/workbook.xml"))
            relationships_xml = ET.fromstring(workbook.read("xl/_rels/workbook.xml.rels"))
            relationships = {item.attrib["Id"]: item.attrib["Target"]
                             for item in relationships_xml.findall(f"{package_rel_ns}Relationship")}
            shared_strings = []
            if "xl/sharedStrings.xml" in workbook.namelist():
                shared_xml = ET.fromstring(workbook.read("xl/sharedStrings.xml"))
                shared_strings = ["".join(text.text or "" for text in item.iter(f"{main_ns}t"))
                                  for item in shared_xml.findall(f"{main_ns}si")]
            sheets = []
            for sheet in workbook_xml.findall(f"{main_ns}sheets/{main_ns}sheet"):
                target = relationships[sheet.attrib[f"{document_rel_ns}id"]]
                path = (posixpath.normpath(target.lstrip("/")) if target.startswith("/")
                        else posixpath.normpath(posixpath.join("xl", target)))
                sheet_xml = ET.fromstring(workbook.read(path))
                rows = []
                for row in sheet_xml.findall(f"{main_ns}sheetData/{main_ns}row"):
                    cells = {}
                    for cell in row.findall(f"{main_ns}c"):
                        reference = re.match(r"([A-Z]+)", cell.attrib.get("r", ""))
                        if not reference:
                            continue
                        column = 0
                        for letter in reference.group(1):
                            column = column * 26 + ord(letter) - ord("A") + 1
                        kind = cell.attrib.get("t")
                        if kind == "inlineStr":
                            value = "".join(text.text or "" for text in cell.iter(f"{main_ns}t"))
                        else:
                            value_node = cell.find(f"{main_ns}v")
                            value = value_node.text if value_node is not None else ""
                            if kind == "s" and value:
                                value = shared_strings[int(value)]
                        cells[column] = value
                    rows.append([cells.get(column, "") for column in range(1, max(cells, default=0) + 1)])
                sheets.append(rows)
            return sheets
    except (zipfile.BadZipFile, KeyError, IndexError, ValueError, ET.ParseError) as exc:
        if isinstance(exc, ValueError) and str(exc) == "The XLSX file is too large to process.":
            raise
        raise ValueError("The XLSX file is invalid or could not be read.") from exc


def source_as_csv(name, content, encoding):
    suffix = Path(name).suffix.lower()
    if suffix == ".xlsx":
        if encoding != "base64" or not isinstance(content, str):
            raise ValueError("The XLSX source could not be read.")
        try:
            binary = base64.b64decode(content, validate=True)
        except ValueError as exc:
            raise ValueError("The XLSX source could not be read.") from exc
        records = []
        for rows in xlsx_rows(binary):
            try:
                records.extend(records_from_rows(rows))
            except ValueError as exc:
                if "must contain ID, Name, and URL" not in str(exc):
                    raise
        if not records:
            raise ValueError("XLSX source must contain ID, Name, and URL columns and at least one test case.")
        return records_to_csv(records)
    if encoding != "text" or not isinstance(content, str):
        raise ValueError("The selected source could not be read as text.")
    if suffix == ".csv":
        return content
    if suffix not in {".tsv", ".txt"}:
        raise ValueError("Supported source formats are CSV, TSV, TXT, and XLSX.")
    delimiter = "\t" if suffix == ".tsv" else None
    try:
        if delimiter is None:
            delimiter = csv.Sniffer().sniff(content[:4096], delimiters=",\t;").delimiter
        rows = list(csv.reader(io.StringIO(content, newline=""), delimiter=delimiter))
    except csv.Error as exc:
        raise ValueError("Text source must be comma-, tab-, or semicolon-delimited with ID, Name, and URL columns.") from exc
    return records_to_csv(records_from_rows(rows))


def failure_diagnostic(stderr):
    messages = []
    if "Missing required variable: JIRA_URL" in stderr:
        messages.append("The Jira server is not configured where this application runs.")
    if "Missing authentication credentials" in stderr:
        messages.append("Jira authentication is not configured where this application runs.")
    if "The supplied Jira URL does not match the configured Jira server" in stderr:
        messages.append("The configured Jira server does not match the issue URL, including its context path.")
    if "Not authenticated at" in stderr:
        messages.append("Jira authentication failed; check the configured account and network access.")
    if messages:
        messages.append("Run the bundled Jira setup or validation utility; see the guide.")
    return " ".join(messages)


class LinkerServer(ThreadingHTTPServer):
    def __init__(self, address):
        super().__init__(address, Handler)
        self.csrf = secrets.token_urlsafe(32)
        self.lock = threading.Lock()
        self.preview = None
        self.busy = False


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def send_data(self, status, content, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def send_json(self, status, payload):
        self.send_data(status, json.dumps(payload).encode("utf-8"), "application/json; charset=utf-8")

    def valid_host(self):
        return self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"

    def do_GET(self):
        if not self.valid_host() or self.path != "/":
            self.send_error(404)
            return
        page = PAGE.read_text(encoding="utf-8").replace("__CSRF_TOKEN__", self.server.csrf)
        self.send_data(200, page.encode("utf-8"), "text/html; charset=utf-8")

    def do_POST(self):
        origin = f"http://127.0.0.1:{self.server.server_port}"
        if (not self.valid_host() or self.headers.get("Origin") != origin
                or not secrets.compare_digest(self.headers.get("X-Request-Token", ""), self.server.csrf)):
            self.send_json(403, {"error": "Request rejected."})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > MAX_BODY:
                raise ValueError("The uploaded file is empty or too large.")
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError("Invalid request.")
            if self.path == "/api/preview":
                self.handle_preview(data)
            elif self.path == "/api/apply":
                self.handle_apply(data)
            else:
                self.send_json(404, {"error": "Not found."})
        except (ValueError, KeyError, TypeError, OSError, csv.Error) as exc:
            self.send_json(400, {"error": str(exc)})

    def handle_preview(self, data):
        with self.server.lock:
            if self.server.busy:
                self.send_json(409, {"error": "A link operation is already running."})
                return
            self.server.preview = None
        jira_url = data["jira_url"].strip()
        if "source_name" in data:
            csv_text = source_as_csv(data["source_name"], data.get("source_content"), data.get("encoding"))
        else:
            csv_text = data["csv"]
        if not isinstance(csv_text, str) or not csv_text:
            raise ValueError("Select a source file.")
        base, issue_key = LINKER.parse_jira_url(jira_url)
        with tempfile.TemporaryDirectory(prefix="jira-url-linker-") as directory:
            path = Path(directory) / "input.csv"
            path.write_text(csv_text, encoding="utf-8", newline="")
            links = LINKER.read_links(path)
        preview = {"target": f"{base}/browse/{issue_key}", "issue_key": issue_key,
               "links": links, "preview_id": secrets.token_urlsafe(24)}
        with self.server.lock:
            if self.server.busy:
                self.send_json(409, {"error": "A link operation is already running."})
                return
            self.server.preview = {**preview, "csv": csv_text}
        self.send_json(200, preview)

    def handle_apply(self, data):
        with self.server.lock:
            preview = self.server.preview
            if self.server.busy:
                self.send_json(409, {"error": "A link operation is already running."})
                return
            if (not preview or data.get("confirm") != preview["issue_key"]
                    or data.get("preview_id") != preview["preview_id"]):
                self.send_json(400, {"error": "Preview the links and enter the exact issue key to confirm."})
                return
            self.server.busy = True
            self.server.preview = None
        try:
            with tempfile.TemporaryDirectory(prefix="jira-url-linker-") as directory:
                path = Path(directory) / "input.csv"
                path.write_text(preview["csv"], encoding="utf-8", newline="")
                result = subprocess.run(
                    [*jira_cli_command(), "apply", "--jira-url", preview["target"],
                     "--csv-file", str(path), "--confirm-target", preview["issue_key"]],
                    input=preview["issue_key"] + "\n", text=True, capture_output=True, timeout=1800,
                )
            verified = [line.removeprefix("Verified: ") for line in result.stderr.splitlines()
                        if line.startswith("Verified: ")]
            if result.returncode:
                diagnostic = failure_diagnostic(result.stderr)
                message = "Link creation stopped. Some links may have been created; check Jira before retrying."
                if diagnostic:
                    message = f"{message} {diagnostic}"
                self.send_json(502, {"error": message,
                                     "verified": verified})
            else:
                self.send_json(200, {"verified": verified, "message": "Link operation completed. Existing links were skipped."})
        except (OSError, subprocess.TimeoutExpired):
            self.send_json(502, {"error": "The Jira command did not complete. Check Jira before retrying."})
        finally:
            with self.server.lock:
                self.server.busy = False


def main():
    parser = argparse.ArgumentParser(description="Start Jira_Url_Linker.")
    parser.add_argument("--port", type=int, default=18793, help="Local HTTP port; use 0 for an available port")
    args = parser.parse_args()
    server = LinkerServer(("127.0.0.1", args.port))
    print(f"Jira_Url_Linker: http://127.0.0.1:{server.server_port}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
