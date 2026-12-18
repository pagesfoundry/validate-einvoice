"""Tests for the PagesFoundry GitHub Action (R5), against a local fake of /v1/einvoice/validate."""

from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import ClassVar

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import validate

FAILED = {
    "kind": "cii_xml",
    "passed": False,
    "profile": "EN16931",
    "summary": {"number": "INV-1", "message": "not a failure", "rule": "x"},
    "xml": {
        "xsd": {"passed": True, "failures": []},
        "schematron": [
            {
                "ruleset": "EN16931-CII",
                "version": "1.3.13",
                "passed": False,
                "failures": [
                    {
                        "rule": "BR-CO-15",
                        "severity": "fatal",
                        "message": "Total with VAT: a, b",
                        "path": "/x",
                    },
                    {
                        "rule": "BR-W",
                        "severity": "warning",
                        "message": "only a warning",
                        "path": None,
                    },
                ],
            }
        ],
    },
}
PDF_FAILED = {
    "kind": "facturx_pdf",
    "passed": False,
    "profile": "EN16931",
    "pdf": {
        "pdfa": {
            "standard": "PDF/A-3B",
            "passed": False,
            "failures": [
                {
                    "clause": "6.2.11.4",
                    "test_number": 1,
                    "description": "Font not embedded",
                    "checks": 2,
                }
            ],
        }
    },
}


class Fake(BaseHTTPRequestHandler):
    seen: ClassVar[list[dict]] = []
    replies: ClassVar[list[tuple[int, dict, dict]]] = []

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"]))
        Fake.seen.append({"path": self.path, "headers": dict(self.headers), "body": body})
        status, payload, headers = Fake.replies.pop(0)
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(payload).encode())

    def log_message(self, *a: object) -> None:
        pass


class ActionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.srv = HTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.srv.server_port}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self) -> None:
        Fake.seen, Fake.replies = [], []
        self.ws = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.ws)
        os.makedirs(os.path.join(self.ws, "invoices", "2026"))
        for name, data in (
            ("invoices/a.xml", b"<rsm:CrossIndustryInvoice/>"),
            ("invoices/2026/b.pdf", b"%PDF-1.7\nbytes"),
            ("invoices/notes.txt", b"skip me"),
        ):
            with open(os.path.join(self.ws, name), "wb") as f:
                f.write(data)
        self.summary = os.path.join(self.ws, "summary.md")
        self.output = os.path.join(self.ws, "output.txt")

    def run_action(self, **extra: str) -> tuple[int, str]:
        env = {
            "PF_API_KEY": "pf_test_gh",
            "PF_BASE_URL": self.base,
            "GITHUB_WORKSPACE": self.ws,
            "PF_PATHS": "invoices/**/*.xml\ninvoices/**/*.pdf\n# a comment\n",
            "GITHUB_STEP_SUMMARY": self.summary,
            "GITHUB_OUTPUT": self.output,
        } | extra
        out = io.StringIO()
        code = validate.main(env, out, sleep=lambda s: None)
        return code, out.getvalue()

    def test_passing_files_exit_zero_and_send_the_right_requests(self) -> None:
        ok = {"kind": "cii_xml", "passed": True, "profile": "EN16931"}
        Fake.replies = [(200, ok | {"kind": "facturx_pdf"}, {}), (200, ok, {})]
        code, out = self.run_action()
        assert code == 0, out
        pdf, xml = Fake.seen  # sorted: invoices/2026/b.pdf before invoices/a.xml
        for r in (pdf, xml):
            assert r["path"] == "/v1/einvoice/validate"
            assert r["headers"]["Authorization"] == "Bearer pf_test_gh"
            assert r["headers"]["Accept"] == "application/json"
        assert pdf["headers"]["Content-Type"].startswith("multipart/form-data; boundary=pf-")
        assert (
            b'name="file"; filename="invoice.pdf"\r\nContent-Type: application/pdf\r\n\r\n%PDF-1.7\nbytes\r\n'
            in pdf["body"]
        )
        assert json.loads(xml["body"]) == {"xml": "<rsm:CrossIndustryInvoice/>"}
        assert "pf_test_gh" not in out
        assert "2 checked, 0 failed" in Path(self.summary).read_text()
        assert Path(self.output).read_text() == "checked=2\nfailed=0\n"

    def test_failed_rules_become_annotations_and_fail_the_step(self) -> None:
        Fake.replies = [(200, PDF_FAILED, {}), (200, FAILED, {})]
        code, out = self.run_action()
        assert code == 1
        assert (
            "::error file=invoices/2026/b.pdf,title=PagesFoundry PDF/A-3B 6.2.11.4::Font not embedded"
            in out
        )
        assert (
            "::error file=invoices/a.xml,title=PagesFoundry EN16931-CII BR-CO-15::Total with VAT%3A a%2C b"
            in out
        )
        assert "only a warning" not in out
        assert "not a failure" not in out
        assert "checked=2\nfailed=2" in Path(self.output).read_text()

    def test_retries_a_503_then_reports_an_api_error(self) -> None:
        problem = {"code": "invalid_request", "detail": "not an invoice"}
        Fake.replies = [
            (503, {}, {"Retry-After": "1"}),
            (422, problem, {}),
            (200, {"passed": True}, {}),
        ]
        code, out = self.run_action()
        assert code == 1
        assert len(Fake.seen) == 3
        assert (
            "::error file=invoices/2026/b.pdf,title=PagesFoundry invalid_request::not an invoice"
            in out
        )

    def test_no_match_fails_unless_allowed_and_a_missing_key_stops_early(self) -> None:
        code, out = self.run_action(PF_PATHS="nothing/*.xml")
        assert code == 1
        assert "::error title=PagesFoundry::No invoice matched" in out
        code, out = self.run_action(PF_PATHS="nothing/*.xml", PF_FAIL_ON_EMPTY="false")
        assert code == 0
        assert "::warning" in out
        code, out = self.run_action(PF_API_KEY=" ")
        assert code == 2
        assert Fake.seen == []


if __name__ == "__main__":
    unittest.main()
