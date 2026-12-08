#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "atlassian-python-api>=3.41.0",
#     "click>=8.1.0",
#     "requests>=2.28.0",
#     "requests-negotiate-sspi>=0.5.2; sys_platform == 'win32'",
# ]
# ///
"""Prepare and create Jira web links from a CSV of named URLs."""

import argparse
import csv
import json
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit


def parse_jira_url(value):
    url = urlsplit(value.strip())
    match = re.fullmatch(r"((?:/[A-Za-z0-9._~-]+)*)/browse/([A-Za-z][A-Za-z0-9_]*-\d+)/?", url.path)
    if (url.scheme != "https" or not url.hostname or url.username or url.password or not match
            or any(part in (".", "..") for part in match.group(1).split("/"))):
        raise ValueError("Provide an HTTPS Jira issue URL in the form https://host/[context/]browse/PROJECT-123.")
    if url.query or url.fragment:
        raise ValueError("The Jira issue URL must not contain a query or fragment.")
    return f"https://{url.netloc}{match.group(1)}", match.group(2).upper()


def read_links(csv_file):
    links = {}
    with Path(csv_file).open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if not reader.fieldnames or len(reader.fieldnames) != len(set(reader.fieldnames)):
            raise ValueError("CSV headers must be present and unique.")
        if not {"ID", "Name", "URL"}.issubset(reader.fieldnames):
            raise ValueError("CSV must contain ID, Name, and URL columns.")
        for line, row in enumerate(reader, 2):
            if None in row:
                raise ValueError(f"CSV row {line}: more fields than headers.")
            identifier = (row.get("ID") or "").strip()
            name = (row.get("Name") or "").strip()
            raw_url = (row.get("URL") or "").strip()
            if not identifier.isdecimal() or not name:
                raise ValueError(f"CSV row {line}: ID must be numeric and Name must not be empty.")
            try:
                destination = urlsplit(raw_url)
                hostname = destination.hostname
                destination.port
            except ValueError as exc:
                raise ValueError(f"CSV row {line}: URL must be a valid absolute HTTP or HTTPS URL.") from exc
            if (destination.scheme.lower() not in {"http", "https"} or not hostname
                    or destination.username is not None or destination.password is not None
                    or any(ord(character) <= 32 or ord(character) == 127 for character in raw_url)
                    or "\\" in raw_url):
                raise ValueError(f"CSV row {line}: URL must be a valid absolute HTTP or HTTPS URL without credentials.")
            if raw_url in links and links[raw_url]["name"] != name:
                raise ValueError(f"CSV row {line}: conflicting names for URL.")
            links[raw_url] = {"id": identifier, "name": name, "url": raw_url}
    if not links:
        raise ValueError("CSV contains no links.")
    return list(links.values())


def existing_urls(client, issue_key):
    return {(link.get("object") or {}).get("url") for link in client.get_issue_remote_links(issue_key) or []}


def apply_links(client, issue_key, links):
    present = existing_urls(client, issue_key)
    for link in links:
        if link["url"] in present:
            print(f"Skipped existing: {link['id']}", file=sys.stderr)
            continue
        try:
            client.create_or_update_issue_remote_links(issue_key, link["url"], link["name"])
            present = existing_urls(client, issue_key)
            if link["url"] not in present:
                raise RuntimeError("Jira did not return the link after creation")
        except Exception as exc:
            raise RuntimeError(f"Stopped at link {link['id']}; its write status may be uncertain: {exc}") from exc
        print(f"Verified: {link['id']}", file=sys.stderr)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Preview or create Jira web links from a CSV of named URLs.")
    parser.add_argument("action", nargs="?", choices=("preview", "apply"), default="preview")
    parser.add_argument("--jira-url", help="HTTPS URL of the Jira issue; prompted for when omitted")
    parser.add_argument("--csv-file", help="Filtered CSV file; prompted for when omitted")
    parser.add_argument("--confirm-target", help="Repeat the issue key to enable apply")
    parser.add_argument("--dry-run", action="store_true", help="Preview only, even when action is apply")
    parser.add_argument("--env-file", help="Jira skill configuration file")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", help="Show the preview as JSON")
    output.add_argument("--quiet", action="store_true", help="Show the target and link count only")
    args = parser.parse_args(argv)
    try:
        jira_base, issue_key = parse_jira_url(args.jira_url or input("Jira issue URL: "))
        links = read_links(args.csv_file or input("Input CSV path: ").strip())
        target = f"{jira_base}/browse/{issue_key}"
        if args.json:
            print(json.dumps({"target": target, "links": links}, ensure_ascii=False, indent=2))
        else:
            print(f"Target: {target}\nLinks to review: {len(links)}")
            if not args.quiet:
                for link in links:
                    print(f"{link['id']} | {link['name']} | {link['url']}")
        if args.action != "apply" or args.dry_run:
            print("Preview only. No Jira changes were made.", file=sys.stderr)
            return 0
        if args.quiet:
            raise ValueError("Apply must display the complete link preview; omit --quiet.")
        if args.confirm_target != issue_key:
            raise ValueError(f"Apply requires --confirm-target {issue_key}.")
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from lib.client import get_jira_client

        client = get_jira_client(args.env_file)
        if client.url.rstrip("/").lower() != jira_base.lower():
            raise ValueError("The supplied Jira URL does not match the configured Jira server.")
        issue = client.issue(issue_key, fields="summary")
        if issue.get("key", "").upper() != issue_key:
            raise ValueError("Jira returned a different issue than requested.")
        existing = existing_urls(client, issue_key)
        pending = [link for link in links if link["url"] not in existing]
        print(f"Jira issue: {issue_key} | {issue.get('fields', {}).get('summary', '')}", file=sys.stderr)
        print(f"Already present: {len(links) - len(pending)}; to create: {len(pending)}", file=sys.stderr)
        if not pending:
            return 0
        answer = input(f"Create {len(pending)} links on {issue_key}? Type {issue_key} to confirm: ").strip()
        if answer != issue_key:
            print("Cancelled. No Jira changes were made.", file=sys.stderr)
            return 1
        apply_links(client, issue_key, pending)
        return 0
    except (OSError, ValueError, csv.Error, RuntimeError, EOFError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
