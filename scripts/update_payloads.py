#!/usr/bin/env python3
"""Build payloads.json (PS5 Payload Manager format) from the repos/ folder.

For each repository listed in repos/*.txt (one per line), query the GitHub API
(/repos/{owner}/{repo}, /releases/latest and /readme), take the first asset
ending in .elf or .bin and build the catalog entry.

A line can pick several files of the release, after "#", as comma-separated
name patterns where * stands for any text (usually the version), e.g.
https://github.com/owner/repo#tool_*.elf,helper.elf. Each file becomes its own
payload, with the version taken from the file name when * matched one.

Files inside a .zip asset are picked as "<zip pattern>/<file pattern>", e.g.
#fan-target*.zip/fan_target_70c.elf. The Payload Manager can only download a
file by URL, so those files are extracted and uploaded to a release of this
GitHub repository (tag "extracted-payloads"), whose description also lists what
each tracked .zip contains, for the management page. "<zip pattern>/" alone
only lists the .zip, so the page can offer its files.

Payloads follow the custom order saved in repos/order.json by the management
page; anything not listed there goes last, in file name order.

No external dependencies (standard library only).
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

# CATALOG_ROOT lets the Action run a copy of this script fetched from the upstream repository.
ROOT = Path(os.environ.get("CATALOG_ROOT") or Path(__file__).resolve().parent.parent)
REPOS_DIR = ROOT / "repos"
ORDER_FILE = REPOS_DIR / "order.json"
OUTPUT_FILE = ROOT / "payloads.json"
CATALOG_NAME = "Personal Repository"
API = "https://api.github.com"
UPLOADS = "https://uploads.github.com"
USER_AGENT = "ps5-personal-payloads-catalog-updater"
EXTENSIONS = (".elf", ".bin")
HOST_TAG = "extracted-payloads"
MAX_ZIP_BYTES = 100 * 1024 * 1024

REPO_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?(?:github\.com/)?"
    r"(?P<owner>[A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/(?P<repo>[A-Za-z0-9._-]+?)"
    r"(?:\.git)?(?:[/?][^#]*)?(?:#(?P<files>.*))?$"
)


class NotFound(Exception):
    pass


def parse_repo(line: str) -> tuple[str, str, list[str]] | None:
    """(owner, repo, file patterns) of a repos/*.txt line; no patterns = the release's first file."""
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    m = REPO_RE.match(line)
    if not m:
        print(f"::warning::Skipping line (invalid URL): {line}")
        return None
    selectors = [x.strip() for x in (m.group("files") or "").split(",") if x.strip()]
    return m.group("owner"), m.group("repo"), selectors


def glob_re(pattern: str) -> re.Pattern:
    return re.compile("^" + "(.*)".join(re.escape(x) for x in pattern.split("*")) + "$", re.IGNORECASE)


def slug(text: str) -> str:
    return re.sub(r"-{2,}", "-", re.sub(r"[^a-z0-9._-]+", "-", text.lower())).strip("-.")


def display_name(name: str, filename: str) -> str:
    """The Payload Manager takes anything after _ - . or a space followed by a digit in the file name
    as a version (fan_target_80c.elf -> "80c") and cuts it off the end of the name in its list, so
    fan_target_70c and fan_target_80c would both show as "fan_target". Keep it as "fan_target (80c)"."""
    stem = re.sub(r"\.(elf|bin)$", "", filename, flags=re.I)
    m = re.search(r"[_\s.-](v?\d+[\d.a-z-]*)", stem, re.I)
    if not m:
        return name
    bare = re.sub(r"^v", "", m.group(1), flags=re.I)
    cut = re.search(rf"[\s_.-]+v?{re.escape(bare)}$", name, re.I)
    if not cut or not name[:cut.start()].strip():
        return name
    return f"{name[:cut.start()].strip()} ({name[cut.start():].lstrip(' _.-')})"


def star_version(match: re.Match | None) -> str:
    """The text * matched, when it looks like a version ("v1.2" -> "1.2"); "" otherwise."""
    star = match.group(1) if match and match.groups() else ""
    return re.sub(r"^[vV]", "", star) if re.match(r"^[vV]?\d", star or "") else ""


def gh_request(method: str, url: str, data: bytes | None = None,
               content_type: str = "application/json") -> dict:
    req = urllib.request.Request(url if url.startswith("http") else API + url, data=data, method=method)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    req.add_header("User-Agent", USER_AGENT)
    if data is not None:
        req.add_header("Content-Type", content_type)
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            body = resp.read()
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise NotFound(url) from e
        raise


def gh_get(path: str) -> dict:
    return gh_request("GET", path)


def gh_send(method: str, path: str, payload: dict) -> dict:
    return gh_request(method, path, json.dumps(payload).encode("utf-8"))


def download(url: str) -> bytes:
    """A public release asset (no token: it would follow the redirect to another host)."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = resp.read(MAX_ZIP_BYTES + 1)
    if len(data) > MAX_ZIP_BYTES:
        raise ValueError(f"larger than {MAX_ZIP_BYTES // (1024 * 1024)} MB")
    return data


class Host:
    """The release of this GitHub repository that serves files extracted from .zip assets.

    Only available inside the Action (GITHUB_REPOSITORY and a GITHUB_TOKEN with contents: write).
    Its description holds a JSON index of every tracked .zip: {"owner/repo": {tag, zip, files, others}}.
    """

    def __init__(self) -> None:
        self.repo = os.environ.get("GITHUB_REPOSITORY", "")
        self.ok = bool(self.repo and os.environ.get("GITHUB_TOKEN"))
        self.release: dict | None = None
        self.index: dict[str, dict] = {}
        self.new_index: dict[str, dict] = {}
        self.failed = False
        if not self.ok:
            return
        try:
            self.release = gh_get(f"/repos/{self.repo}/releases/tags/{HOST_TAG}")
            m = re.search(r"```json\s*(\{.*\})\s*```", self.release.get("body") or "", re.DOTALL)
            self.index = json.loads(m.group(1)).get("zips", {}) if m else {}
        except NotFound:
            pass
        except Exception as e:
            print(f"::warning::Could not read the {HOST_TAG} release ({e}); .zip payloads are not updated")
            self.ok = False

    def ensure_release(self) -> dict:
        if self.release is None:
            self.release = gh_send("POST", f"/repos/{self.repo}/releases", {
                "tag_name": HOST_TAG,
                "name": "Extracted payloads",
                "body": "",
                "make_latest": "false",
            })
            self.release.setdefault("assets", [])
        return self.release

    def upload(self, name: str, data: bytes) -> str:
        """Download URL of the file, uploading it unless an asset with that name already exists."""
        release = self.ensure_release()
        for a in release.get("assets", []):
            if a["name"] == name:
                return a["browser_download_url"]
        url = f"{UPLOADS}/repos/{self.repo}/releases/{release['id']}/assets?name={urllib.parse.quote(name)}"
        asset = gh_request("POST", url, data, "application/octet-stream")
        release.setdefault("assets", []).append(asset)
        return asset["browser_download_url"]

    def finish(self, keep_urls: set[str], tracked: set[str]) -> None:
        """Save the .zip index and delete extracted files that no payload uses anymore."""
        if not self.ok:
            return
        index = {k: v for k, v in {**self.index, **self.new_index}.items() if k in tracked}
        if self.release is None and not index:
            return
        try:
            release = self.ensure_release()
            body = ("Files extracted from .zip releases by the update script, for the PS5 Payload Manager. "
                    "Managed automatically: don't edit or delete.\n\n```json\n"
                    + json.dumps({"zips": index}, indent=1, sort_keys=True) + "\n```\n")
            if body != (release.get("body") or ""):
                gh_send("PATCH", f"/repos/{self.repo}/releases/{release['id']}", {"body": body})
            if self.failed:
                return   # something went wrong this run: don't clean up
            for a in list(release.get("assets", [])):
                if a["browser_download_url"] not in keep_urls:
                    gh_request("DELETE", f"/repos/{self.repo}/releases/assets/{a['id']}")
                    print(f"Deleted the unused extracted file {a['name']}")
        except Exception as e:
            print(f"::warning::Could not update the {HOST_TAG} release ({e})")


HOST: Host | None = None


def zip_files(owner: str, repo: str, key: str, tag: str, zasset: dict) -> tuple[zipfile.ZipFile, dict]:
    """Open a .zip asset and record its contents in the host index. Returns (zip, checksums)."""
    zf = zipfile.ZipFile(io.BytesIO(download(zasset["browser_download_url"])))
    names = [i.filename for i in zf.infolist() if not i.is_dir()]
    base = lambda n: n.rsplit("/", 1)[-1]
    sums: dict[str, str] = {}
    others = []
    for n in names:
        b = base(n).lower()
        if b.endswith(EXTENSIONS):
            continue
        if b.startswith("sha256sum") or b.endswith(".sha256"):
            for line in zf.read(n).decode("utf-8", "replace").splitlines():
                m = re.match(r"^([0-9a-fA-F]{64})\s+\*?(.+?)\s*$", line)
                if m:
                    sums[base(m.group(2)).lower()] = m.group(1).lower()
        elif not re.match(r"^(readme|license|licence|changelog)", b):
            others.append(base(n))
    if HOST is not None:
        HOST.new_index[key] = {
            "tag": tag,
            "zip": zasset["name"],
            "files": [base(n) for n in names if n.lower().endswith(EXTENSIONS)],
            "others": others,
        }
    return zf, sums


def build_entries(owner: str, repo: str, selectors: list[str], previous: dict[str, dict]) -> list[dict]:
    """Catalog entries of a GitHub repository: its first .elf/.bin, or one per file chosen by `selectors`."""
    info = gh_get(f"/repos/{owner}/{repo}")
    try:
        release = gh_get(f"/repos/{owner}/{repo}/releases/latest")
    except NotFound:
        print(f"::warning::{owner}/{repo}: no published release")
        return []

    all_assets = release.get("assets", [])
    assets = [a for a in all_assets if a.get("name", "").lower().endswith(EXTENSIONS)]
    loose = [s for s in selectors if "/" not in s]
    zipped = [s for s in selectors if "/" in s]
    tag = release.get("tag_name") or ""
    if not assets and not zipped:
        print(f"::warning::{owner}/{repo}: release {tag} has no .elf/.bin asset")
        return []

    tag_version = re.sub(r"^[vV](?=\d)", "", tag) or tag
    full_owner, full_repo = info["full_name"].split("/", 1)
    base_id = f"{full_owner}-{full_repo}".lower()
    key = f"{owner}/{repo}".lower()
    # Release day (ISO date): the Payload Manager's tie-breaker when versions compare equal.
    published = release.get("published_at") or ""
    last_update = published[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", published) else ""
    readme = get_readme_url(owner, repo)

    used: set[str] = set()

    def entry_id_for(pattern: str) -> tuple[str, str]:
        stem = re.sub(r"\.(elf|bin)$", "", pattern, flags=re.IGNORECASE).replace("*", "").strip(" ._-")
        stem = re.sub(r"([._-])[._-]+", r"\1", stem) or full_repo
        entry_id = f"{base_id}-{slug(stem)}" if slug(stem) else base_id
        while entry_id in used:
            entry_id += "-2"
        used.add(entry_id)
        return entry_id, stem

    # (asset, id, name, version) for each file to publish; asset None = keep the previous entry.
    picked: list[tuple[dict | None, str, str, str]] = []

    def keep_previous(entry_id: str) -> None:
        if entry_id in previous:
            picked.append((None, entry_id, "", ""))

    if not selectors:
        picked.append((assets[0], base_id, info.get("name") or full_repo, tag_version))
    for pattern in loose:
        entry_id, stem = entry_id_for(pattern)
        rx = glob_re(pattern)
        match = next(((a, m) for a in assets if (m := rx.match(a["name"]))), None)
        if match is None:
            # The file is gone from this release (renamed?): keep what was published before.
            print(f"::warning::{owner}/{repo}: no file matching {pattern} in release {tag}")
            keep_previous(entry_id)
            continue
        asset, m = match
        picked.append((asset, entry_id, stem, star_version(m) or tag_version))

    # Files inside .zip assets, grouped by .zip.
    by_zip: dict[str, list[str]] = {}
    for s in zipped:
        zp, inner = s.split("/", 1)
        by_zip.setdefault(zp, [])
        if inner.strip():
            by_zip[zp].append(inner.strip())
    for zp, inners in by_zip.items():
        ids = [entry_id_for(p) for p in inners]
        zrx = glob_re(zp)
        zmatch = next(((a, m) for a in all_assets if a.get("name", "").lower().endswith(".zip")
                       and (m := zrx.match(a["name"]))), None)
        if zmatch is None:
            print(f"::warning::{owner}/{repo}: no .zip matching {zp} in release {tag}")
            for entry_id, _ in ids:
                keep_previous(entry_id)
            continue
        zasset, zm = zmatch
        try:
            zf, sums = zip_files(owner, repo, key, tag, zasset)
        except Exception as e:
            print(f"::warning::{owner}/{repo}: could not read {zasset['name']} ({e})")
            if HOST is not None:
                HOST.failed = True
            for entry_id, _ in ids:
                keep_previous(entry_id)
            continue
        members = [i.filename for i in zf.infolist() if not i.is_dir() and i.filename.lower().endswith(EXTENSIONS)]
        for pattern, (entry_id, stem) in zip(inners, ids):
            rx = glob_re(pattern)
            match = next(((n, m) for n in members if (m := rx.match(n.rsplit("/", 1)[-1]))), None)
            if match is None:
                print(f"::warning::{owner}/{repo}: no file matching {pattern} in {zasset['name']}")
                keep_previous(entry_id)
                continue
            member, m = match
            name = member.rsplit("/", 1)[-1]
            data = zf.read(member)
            sha = hashlib.sha256(data).hexdigest()
            expected = sums.get(name.lower())
            if expected and expected != sha:
                print(f"::warning::{owner}/{repo}: {name} doesn't match the SHA256SUMS in {zasset['name']}; skipped")
                keep_previous(entry_id)
                continue
            if HOST is None or not HOST.ok:
                print(f"::warning::{owner}/{repo}: {name} is inside a .zip and can only be published by the Action")
                keep_previous(entry_id)
                continue
            asset_name = re.sub(r"[^A-Za-z0-9._-]+", ".", f"{owner}__{repo}__{sha[:12]}__{name}")
            try:
                url = HOST.upload(asset_name, data)
            except Exception as e:
                print(f"::warning::{owner}/{repo}: could not upload {name} ({e})")
                HOST.failed = True
                keep_previous(entry_id)
                continue
            fake_asset = {"name": name, "browser_download_url": url, "digest": f"sha256:{sha}"}
            picked.append((fake_asset, entry_id, stem, star_version(m) or star_version(zm) or tag_version))

    entries = []
    for asset, entry_id, name, version in picked:
        if asset is None:
            entries.append(previous[entry_id])
            continue
        entry = {
            "id": entry_id,
            "name": display_name(name, asset["name"]),
            "description": (info.get("description") or "").strip(),
            "filename": asset["name"],
            "version": version,
            "url": asset["browser_download_url"],
            "author": full_owner,
            "source": info.get("html_url") or f"https://github.com/{full_owner}/{full_repo}",
        }
        if last_update:
            entry["last_update"] = last_update
        # SHA-256 of the file, which GitHub only computes for assets uploaded since mid-2025.
        # The Payload Manager rejects the whole entry on a malformed value, so only add a valid one.
        digest = asset.get("digest") or ""
        if digest.lower().startswith("sha256:") and re.fullmatch(r"[0-9a-fA-F]{64}", digest[7:]):
            entry["checksum"] = digest[7:].lower()
            # Same file as before (a new release that didn't change it): keep its version and date,
            # so the Payload Manager doesn't offer an update that changes nothing.
            prev = previous.get(entry_id) or {}
            if prev.get("checksum") == entry["checksum"] and prev.get("version"):
                entry["version"] = prev["version"]
                if prev.get("last_update"):
                    entry["last_update"] = prev["last_update"]
        if readme:
            entry["details_url"] = readme
        entries.append(entry)
    return entries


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
    global HOST
    HOST = Host()
    previous = load_previous()
    order = load_order()
    payloads: list[tuple[int, int, dict]] = []   # (position in order.json, read order, entry)
    seen: set[str] = set()
    tracked: set[str] = set()

    lines: list[tuple[str, str]] = []   # (file name, line)
    for f in sorted(REPOS_DIR.glob("*.txt"), key=lambda x: x.name.lower()):
        lines += [(f.name, line) for line in f.read_text(encoding="utf-8").splitlines()]

    for file_name, line in lines:
        parsed = parse_repo(line)
        if not parsed:
            continue
        owner, repo, selectors = parsed
        key = f"{owner}-{repo}".lower()
        if key in seen:
            continue
        seen.add(key)
        tracked.add(f"{owner}/{repo}".lower())

        try:
            entries = build_entries(owner, repo, selectors, previous)
        except NotFound:
            print(f"::warning::{owner}/{repo}: repository not found")
            continue
        except Exception as e:  # network error / rate limit: keep the previous entries
            print(f"::warning::{owner}/{repo}: API error ({e}); keeping previous entries")
            HOST.failed = True
            source = f"https://github.com/{owner}/{repo}".lower()
            entries = [p for p in previous.values()
                       if p["id"] == key or str(p.get("source", "")).lower() == source]

        pos = order.get(f"{owner}/{repo}".lower(), order.get("file:" + file_name.lower(), len(order)))
        for entry in entries:
            payloads.append((pos, len(payloads), entry))
            print(f"OK  {owner}/{repo} -> {entry['filename']} ({entry['version']})")

    payloads.sort(key=lambda x: (x[0], x[1]))
    HOST.finish({entry["url"] for _, _, entry in payloads}, tracked)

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
