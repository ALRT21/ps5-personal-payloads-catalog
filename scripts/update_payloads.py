#!/usr/bin/env python3
"""Build payloads.json (PS5 Payload Manager format) from the repos/ folder.

For each repository listed in repos/*.txt (one per line), query the GitHub API
(/repos/{owner}/{repo}, /releases/latest and /readme), take the first asset
ending in .elf or .bin and build the catalog entry.

Payloads follow the custom order saved in repos/order.json by the management
page; anything not listed there goes last, in file name order.

No external dependencies (standard library only).
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

# CATALOG_ROOT lets the Action run a copy of this script fetched from the upstream repository.
ROOT = Path(os.environ.get("CATALOG_ROOT") or Path(__file__).resolve().parent.parent)
REPOS_DIR = ROOT / "repos"
ORDER_FILE = REPOS_DIR / "order.json"
OUTPUT_FILE = ROOT / "payloads.json"
CATALOG_NAME = "Personal Repository"
API = "https://api.github.com"
EXTENSIONS = (".elf", ".bin")

REPO_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?(?:github\.com/)?"
    r"(?P<owner>[A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/(?P<repo>[A-Za-z0-9._-]+?)"
    r"(?:\.git)?(?:[/?#].*)?$"
)


class NotFound(Exception):
    pass


def parse_repo(line: str) -> tuple[str, str] | None:
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    m = REPO_RE.match(line)
    if not m:
        print(f"::warning::Skipping line (invalid URL): {line}")
        return None
    return m.group("owner"), m.group("repo")


def gh_get(path: str) -> dict:
    req = urllib.request.Request(API + path)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    req.add_header("User-Agent", "ps5-personal-payloads-catalog-updater")
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise NotFound(path) from e
        raise


def build_entry(owner: str, repo: str) -> dict | None:
    info = gh_get(f"/repos/{owner}/{repo}")
    try:
        release = gh_get(f"/repos/{owner}/{repo}/releases/latest")
    except NotFound:
        print(f"::warning::{owner}/{repo}: no published release")
        return None

    asset = next(
        (a for a in release.get("assets", [])
         if a.get("name", "").lower().endswith(EXTENSIONS)),
        None,
    )
    if asset is None:
        print(f"::warning::{owner}/{repo}: release {release.get('tag_name')} has no .elf/.bin asset")
        return None

    tag = release.get("tag_name") or ""
    version = re.sub(r"^[vV](?=\d)", "", tag) or tag
    full_owner, full_repo = info["full_name"].split("/", 1)

    entry = {
        "id": f"{full_owner}-{full_repo}".lower(),
        "name": info.get("name") or full_repo,
        "description": (info.get("description") or "").strip(),
        "filename": asset["name"],
        "version": version,
        "url": asset["browser_download_url"],
        "author": full_owner,
        "source": info.get("html_url") or f"https://github.com/{full_owner}/{full_repo}",
    }
    # Release day (ISO date): the Payload Manager's tie-breaker when versions compare equal.
    published = release.get("published_at") or ""
    if re.match(r"^\d{4}-\d{2}-\d{2}", published):
        entry["last_update"] = published[:10]
    # SHA-256 of the file, which GitHub only computes for assets uploaded since mid-2025.
    # The Payload Manager rejects the whole entry on a malformed value, so only add a valid one.
    digest = asset.get("digest") or ""
    if digest.lower().startswith("sha256:") and re.fullmatch(r"[0-9a-fA-F]{64}", digest[7:]):
        entry["checksum"] = digest[7:].lower()
    readme = get_readme_url(owner, repo)
    if readme:
        entry["details_url"] = readme
    return entry


def get_readme_url(owner: str, repo: str) -> str:
    """Raw URL of the repository README, shown by the Payload Manager ("" if there is none)."""
    try:
        return gh_get(f"/repos/{owner}/{repo}/readme").get("download_url") or ""
    except NotFound:
        return ""
    except Exception as e:  # the README is optional: never drop the payload because of it
        print(f"::warning::{owner}/{repo}: could not get the README ({e})")
        return ""


def load_previous() -> dict[str, dict]:
    """Current payloads.json entries keyed by id (used as a fallback)."""
    try:
        data = json.loads(OUTPUT_FILE.read_text(encoding="utf-8"))
        return {p["id"]: p for p in data.get("payloads", []) if "id" in p}
    except (FileNotFoundError, ValueError, KeyError, TypeError):
        return {}


def load_order() -> dict[str, int]:
    """Position of each entry in repos/order.json, keyed by "owner/repo" or "file:<name>" (lowercase)."""
    try:
        data = json.loads(ORDER_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError as e:
        print(f"::warning::repos/order.json is not valid JSON ({e}); ignoring it")
        return {}
    order: dict[str, int] = {}
    for i, item in enumerate(data.get("order", []) if isinstance(data, dict) else []):
        if not isinstance(item, dict):
            continue
        if item.get("repo"):
            order.setdefault(str(item["repo"]).lower(), i)
        elif item.get("file"):
            order.setdefault("file:" + str(item["file"]).lower(), i)
    return order


def main() -> int:
    previous = load_previous()
    order = load_order()
    payloads: list[tuple[int, int, dict]] = []   # (position in order.json, read order, entry)
    seen: set[str] = set()

    lines: list[tuple[str, str]] = []   # (file name, line)
    for f in sorted(REPOS_DIR.glob("*.txt"), key=lambda x: x.name.lower()):
        lines += [(f.name, line) for line in f.read_text(encoding="utf-8").splitlines()]

    for file_name, line in lines:
        parsed = parse_repo(line)
        if not parsed:
            continue
        owner, repo = parsed
        key = f"{owner}-{repo}".lower()
        if key in seen:
            continue
        seen.add(key)

        try:
            entry = build_entry(owner, repo)
        except NotFound:
            print(f"::warning::{owner}/{repo}: repository not found")
            continue
        except Exception as e:  # network error / rate limit: keep the previous entry
            print(f"::warning::{owner}/{repo}: API error ({e}); keeping previous entry")
            entry = previous.get(key)

        if entry:
            pos = order.get(f"{owner}/{repo}".lower(), order.get("file:" + file_name.lower(), len(order)))
            payloads.append((pos, len(payloads), entry))
            print(f"OK  {owner}/{repo} -> {entry['filename']} ({entry['version']})")

    payloads.sort(key=lambda x: (x[0], x[1]))
    catalog = {"name": CATALOG_NAME, "payloads": [entry for _, _, entry in payloads]}
    new_text = json.dumps(catalog, indent=2, ensure_ascii=False) + "\n"
    old_text = OUTPUT_FILE.read_text(encoding="utf-8") if OUTPUT_FILE.exists() else ""

    if new_text != old_text:
        OUTPUT_FILE.write_text(new_text, encoding="utf-8")
        print(f"payloads.json updated ({len(payloads)} payload(s))")
    else:
        print("payloads.json unchanged")
    return 0


if __name__ == "__main__":
    sys.exit(main())
