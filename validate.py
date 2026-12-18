"""PagesFoundry GitHub Action: validate committed e-invoices (R5).

Every file the `paths` globs match is sent to POST /v1/einvoice/validate (a PDF as a multipart upload,
XML as JSON). Each failed rule becomes a GitHub error annotation on that file, the step summary gets a
table, and the step fails when any file does not pass. Standard library only, so it runs on any
runner with Python 3.9+. The key is read from the environment and never printed.
"""

from __future__ import annotations

import glob
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Iterator
from typing import Any

VERSION = "0.1.0"
RETRY_STATUSES = {429, 500, 502, 503, 504}
MAX_BYTES = 10 * 1024 * 1024  # the endpoint's upload limit


def find_files(patterns: str, root: str = ".") -> list[str]:
    found: set[str] = set()
    for pattern in (p.strip() for p in patterns.splitlines()):
        if not pattern or pattern.startswith("#"):
            continue
        for path in glob.glob(os.path.join(root, pattern), recursive=True):
            if os.path.isfile(path) and path.lower().endswith((".xml", ".pdf")):
                found.add(os.path.relpath(path, root))
    return sorted(found)


def build_request(base_url: str, key: str, path: str, data: bytes) -> urllib.request.Request:
    if not base_url.startswith(("https://", "http://")):
        raise ValueError("base-url must be an http(s) URL")
    headers = {
        "Authorization": f"Bearer {key}",
        "Accept": "application/json",
        "User-Agent": f"pagesfoundry-github-action/{VERSION}",
    }
    if path.lower().endswith(".pdf"):
        boundary = f"pf-{uuid.uuid4().hex}"
        body = (
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="invoice.pdf"\r\n'
                "Content-Type: application/pdf\r\n\r\n"
            ).encode()
            + data
            + f"\r\n--{boundary}--\r\n".encode()
        )
        headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
    else:
        body = json.dumps({"xml": data.decode("utf-8")}).encode()
        headers["Content-Type"] = "application/json"
    return urllib.request.Request(  # noqa: S310 (scheme checked above)
        f"{base_url.rstrip('/')}/v1/einvoice/validate", body, headers, method="POST"
    )


def send(
    req: urllib.request.Request, retries: int = 3, sleep: Any = time.sleep
) -> tuple[int, dict[str, Any]]:
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=120) as res:  # noqa: S310 (https base URL by default)
                return res.status, json.loads(res.read() or b"{}")
        except urllib.error.HTTPError as e:
            with e:
                if e.code in RETRY_STATUSES and attempt < retries:
                    wait = e.headers.get("Retry-After", "")
                    sleep(
                        min(float(wait), 30.0)
                        if wait.replace(".", "", 1).isdigit()
                        else 2.0**attempt
                    )
                    continue
                try:
                    return e.code, json.loads(e.read() or b"{}")
                except ValueError:
                    return e.code, {}
        except urllib.error.URLError:
            if attempt < retries:
                sleep(2.0**attempt)
                continue
            raise
    raise AssertionError("unreachable")


def failures(node: Any, part: str = "") -> Iterator[tuple[str, str, str]]:
    """Every failed rule in a verdict as (rule, message, part): Schematron/XSD failures carry rule and
    message (warnings are skipped), veraPDF ones clause and description, plain strings are messages."""
    if isinstance(node, dict):
        if "message" in node and "rule" in node:
            if (node.get("severity") or node.get("flag") or "fatal") != "warning":
                yield str(node["rule"]), str(node["message"]), part
            return
        if "clause" in node and "description" in node:
            yield str(node["clause"]), str(node["description"]), part
            return
        here = str(node.get("ruleset") or node.get("standard") or part)
        for k, v in node.items():
            if k != "summary":
                yield from failures(v, here if (k in ("failures", "errors") or here != part) else k)
    elif isinstance(node, list):
        for item in node:
            if isinstance(item, str):
                yield "", item, part
            else:
                yield from failures(item, part)


def esc(s: str) -> str:
    """GitHub workflow-command escaping for messages and properties."""
    return (
        s.replace("%", "%25")
        .replace("\r", "%0D")
        .replace("\n", "%0A")
        .replace(":", "%3A")
        .replace(",", "%2C")
    )


def main(env: dict[str, str] | None = None, out: Any = sys.stdout, sleep: Any = time.sleep) -> int:
    env = dict(os.environ) if env is None else env
    key = env.get("PF_API_KEY", "").strip()
    if not key:
        print("::error title=PagesFoundry::Set the api-key input (a repository secret).", file=out)
        return 2
    base = env.get("PF_BASE_URL") or "https://api.pagesfoundry.com"
    files = find_files(env.get("PF_PATHS", ""), env.get("GITHUB_WORKSPACE", "."))
    root = env.get("GITHUB_WORKSPACE", ".")
    rows: list[str] = []
    failed = 0
    for path in files:
        with open(os.path.join(root, path), "rb") as f:
            data = f.read()
        if len(data) > MAX_BYTES:
            print(
                f"::error file={esc(path)},title=PagesFoundry::Over the 10 MB upload limit.",
                file=out,
            )
            failed += 1
            rows.append(f"| `{path}` | too large | |")
            continue
        status, verdict = send(build_request(base, key, path, data), sleep=sleep)
        if status != 200:
            code = verdict.get("code", f"http_{status}")
            detail = verdict.get("detail") or verdict.get("title") or ""
            print(
                f"::error file={esc(path)},title=PagesFoundry {esc(code)}::{esc(detail)}", file=out
            )
            failed += 1
            rows.append(f"| `{path}` | error `{code}` | |")
            continue
        if verdict.get("passed"):
            print(f"ok  {path} ({verdict.get('profile') or verdict.get('kind')})", file=out)
            rows.append(f"| `{path}` | passed | {verdict.get('profile') or ''} |")
            continue
        failed += 1
        listed = list(
            failures({k: v for k, v in verdict.items() if k in ("xml", "pdf", "xsd", "schematron")})
        )
        for rule, message, part in listed or [("", "Did not pass; see the API response.", "")]:
            title = " ".join(x for x in ("PagesFoundry", part, rule) if x)
            print(f"::error file={esc(path)},title={esc(title)}::{esc(message)}", file=out)
        rows.append(
            f"| `{path}` | **failed** ({len(listed)} rules) | {verdict.get('profile') or ''} |"
        )
    if not files:
        msg = "No invoice matched the paths input."
        empty_fails = env.get("PF_FAIL_ON_EMPTY", "true").lower() != "false"
        print(f"::{'error' if empty_fails else 'warning'} title=PagesFoundry::{msg}", file=out)
        if empty_fails:
            failed = 1
    if env.get("GITHUB_STEP_SUMMARY"):
        with open(env["GITHUB_STEP_SUMMARY"], "a") as s:
            s.write(
                f"### PagesFoundry e-invoice validation\n\n{len(files)} checked, {failed} failed\n\n"
            )
            if rows:
                s.write(
                    "| File | Result | Profile |\n| --- | --- | --- |\n" + "\n".join(rows) + "\n"
                )
    if env.get("GITHUB_OUTPUT"):
        with open(env["GITHUB_OUTPUT"], "a") as o:
            o.write(f"checked={len(files)}\nfailed={failed}\n")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
