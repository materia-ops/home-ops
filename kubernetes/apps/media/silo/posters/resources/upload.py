#!/usr/bin/env python3
"""Give Silo the posters that Posterflow has prepared.

Reads SILO_URL, SILO_API_KEY (an unscoped administrator key), ASSETS (one folder
per title holding poster.jpg and SeasonNN.jpg) and LIBRARIES (comma-separated
library folders as Silo sees them). A title gets the set whose folder has the
same name as its media folder. MODE=list logs what would change, MODE=upload
uploads it, which also locks that poster in Silo.

A poster Silo already shows is skipped, so a run that stops early is finished by
the next one. Any other poster is replaced, one chosen by hand included. Exits 1
when Silo cannot be reached, a library has no titles, or any poster fails.
"""
import hashlib
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

URL = os.environ.get("SILO_URL", "").rstrip("/")
KEY = os.environ.get("SILO_API_KEY", "").strip()
ASSETS = os.environ.get("ASSETS", "/posters")
LIBRARIES = [path.strip().rstrip("/") for path in os.environ.get("LIBRARIES", "").split(",") if path.strip()]
MODE = os.environ.get("MODE", "list")
ATTEMPTS = 3
MAX_BYTES = 10 * 1024 * 1024
MAX_FAILURES = 5
REQUEST_TIMEOUT = 120
SEASON = re.compile(r"Season(\d+)\.jpg")


def call(path, params=None, body=None, headers=None):
    query = f"?{urllib.parse.urlencode(params)}" if params else ""
    request = urllib.request.Request(f"{URL}/api/v2{path}{query}", data=body, headers={
        "Accept": "application/json", "Authorization": f"Bearer {KEY}", **(headers or {})})
    for attempt in range(1, ATTEMPTS + 1):
        last = attempt == ATTEMPTS or body is not None
        try:
            with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            if error.code == 429 and attempt < ATTEMPTS:
                wait = error.headers.get("Retry-After", "")
                time.sleep(min(int(wait), 60) if wait.isdigit() else 5)
                continue
            if error.code < 500 or last:
                detail = error.read(300).decode(errors="replace")
                raise RuntimeError(f"Silo answered {error.code} to {path}: {detail}") from None
        except (OSError, ValueError, http.client.HTTPException) as error:
            if last:
                reason = getattr(error, "reason", "")
                raise RuntimeError(f"Silo gave no usable answer to {path}: {type(error).__name__} {reason}") from None
        time.sleep(5 * attempt)


def pages(path, params=None, headers=None):
    params = dict(params or {})
    while True:
        page = call(path, params, headers=headers)
        yield from page["items"]
        more = page.get("page") or {}
        if not more.get("has_more"):
            return
        params["cursor"] = more["next_cursor"]


def media_folder(path):
    for library in LIBRARIES:
        if path.startswith(f"{library}/"):
            folder, _, rest = path[len(library) + 1:].partition("/")
            return (library, folder) if rest else None
    return None


def find_titles(sets):
    titles, seen = {}, dict.fromkeys(LIBRARIES, 0)
    for kind in ("movie", "episode"):
        for item in pages("/admin/catalog/items", {"include_file_paths": "true", "limit": 200, "type": kind}):
            for version in item["versions"]:
                found = media_folder(version.get("file_path") or "")
                if not found:
                    continue
                library, folder = found
                seen[library] += 1
                content_id = item["content_id"] if kind == "movie" else item.get("series_id")
                if not content_id:
                    continue
                title = titles.setdefault(content_id, {
                    "name": item["title"] if kind == "movie" else item.get("series_title", ""),
                    "poster": item.get("poster_url", ""), "series": kind == "episode", "folders": set()})
                title["folders"].add(folder)
    empty = [library for library, count in seen.items() if not count]
    if empty:
        raise RuntimeError(f"Silo lists no files in {', '.join(empty)}")
    for title in titles.values():
        title["set"] = next((folder for folder in sorted(title["folders"]) if folder in sets), None)
    return titles


def read_poster(folder, name):
    """Return the file and the part of Silo's address for it: the first 8 digits of its SHA-256."""
    with open(os.path.join(ASSETS, folder, name), "rb") as file:
        data = file.read()
    return data, f"/{hashlib.sha256(data).hexdigest()[:8]}/poster/"


def upload(content_id, data, mark):
    boundary = uuid.uuid4().hex
    body = b"".join([
        f'--{boundary}\r\nContent-Disposition: form-data; name="type"\r\n\r\nposter\r\n'.encode(),
        f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="poster.jpg"\r\n'.encode(),
        b"Content-Type: image/jpeg\r\n\r\n", data, f"\r\n--{boundary}--\r\n".encode()])
    path = f"/admin/items/{urllib.parse.quote(content_id, safe='')}/images/upload"
    stored = call(path, body=body, headers={"Content-Type": f"multipart/form-data; boundary={boundary}"}).get("stored_path", "")
    if mark not in stored:
        sys.exit(f"Silo stored an upload as {stored}, so the next run could not tell that it is there")


def wanted_posters(content_id, title, profile):
    files = sorted(os.listdir(os.path.join(ASSETS, title["set"])))
    if "poster.jpg" in files:
        yield content_id, "poster", title["poster"], "poster.jpg"
    numbers = {int(match[1]): name for name in files if (match := SEASON.fullmatch(name))}
    if not title["series"] or not numbers:
        return
    path = f"/catalog/series/{urllib.parse.quote(content_id, safe='')}/seasons"
    for season in pages(path, headers={"X-Profile-Id": profile}):
        name = numbers.get(season["season_number"])
        if name:
            yield season["content_id"], f"season {season['season_number']}", season.get("poster_url") or "", name


def main():
    if not URL or not KEY or not LIBRARIES or MODE not in ("list", "upload"):
        sys.exit("SILO_URL, SILO_API_KEY and LIBRARIES must be set, and MODE must be list or upload")
    if not KEY.isascii() or not KEY.isprintable():
        sys.exit("SILO_API_KEY holds characters that no API key has")
    sets = {entry.name for entry in os.scandir(ASSETS) if entry.is_dir()}
    if not sets:
        sys.exit(f"{ASSETS} holds no poster sets")
    profile = next((p["id"] for p in call("/profiles")["items"] if p.get("is_primary")), None)
    if not profile:
        sys.exit("SILO_API_KEY is not a key for a whole administrator account")
    titles = find_titles(sets)
    current = changed = failed = in_a_row = 0
    for content_id, title in sorted(titles.items(), key=lambda entry: entry[1]["name"]):
        if not title["set"]:
            print(f"NO SET {title['name']}: {', '.join(sorted(title['folders']))}")
            continue
        posters = []
        try:
            for poster in wanted_posters(content_id, title, profile):
                posters.append(poster)
        except (KeyError, OSError, RuntimeError) as error:
            failed += 1
            print(f"FAILED {title['name']}: {error!r}")
        for target, what, shown, name in posters:
            try:
                data, mark = read_poster(title["set"], name)
            except OSError as error:
                failed += 1
                print(f"FAILED {title['name']}, {what}: {error}")
                continue
            if mark in shown:
                current += 1
                continue
            if len(data) > MAX_BYTES:
                print(f"TOO BIG {title['name']}, {what}: {len(data)} bytes")
                continue
            if MODE == "upload":
                try:
                    upload(target, data, mark)
                except RuntimeError as error:
                    failed += 1
                    in_a_row += 1
                    print(f"FAILED {title['name']}, {what}: {error}")
                    if in_a_row == MAX_FAILURES:
                        sys.exit(f"stopped after {in_a_row} failed uploads in a row")
                    continue
                in_a_row = 0
            changed += 1
            print(f"{'UPLOADED' if MODE == 'upload' else 'WOULD UPLOAD'} {title['name']}, {what}")
    missing = sum(not title["set"] for title in titles.values())
    print(f"{len(titles)} titles, {missing} without a poster set; posters: {current} already right, "
          f"{changed} {'uploaded' if MODE == 'upload' else 'to upload'}, {failed} failed")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as error:
        sys.exit(str(error))
