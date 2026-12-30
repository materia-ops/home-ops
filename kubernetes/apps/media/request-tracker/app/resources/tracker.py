#!/usr/bin/env python3
"""Log how far each open Seerr request has come on its way to Silo.

Reads SEERR_URL and SEERR_API_KEY, SILO_URL and SILO_API_KEY (scope
admin:catalog:paths), and <NAME>_URL and <NAME>_API_KEY for each name in MOVIES,
MOVIES_4K and SERIES. It only reads: nothing is changed in any app.

Prints one JSON line per movie or season that is not in Silo yet, then one
summary line. "hours" is the time in that stage and "late" says whether that is
over the stage's limit in LIMITS. A season that is late in several stages gets a
line for each, so that one fault never hides another. A request Seerr closed in
the last two days is listed only if Silo lacks a file. No user names are printed.
Files are matched by name, because Silo and Sonarr can number the same episode
differently. The 4K copies are not in Silo, so those requests end at the import.

Exits 1 when an app cannot be read or an answer has an unexpected shape.
"""
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

MOVIES = ("RADARR", "RADARR_ANIME")
MOVIES_4K = ("RADARR_4K",)
SERIES = ("SONARR", "SONARR_ANIME")
WAITING, NOT_IN_ARR, NOT_GRABBED, GRABBED, NOT_IN_SILO, NOT_RELEASED, DONE = STAGES = (
    "waiting_for_approval", "not_in_arr", "not_grabbed", "grabbed", "not_in_silo", "not_released", "in_silo")
LIMITS = {NOT_IN_ARR: 1, NOT_GRABBED: 168, GRABBED: 24, NOT_IN_SILO: 2}
PENDING, APPROVED, DECLINED, FAILED, COMPLETED = 1, 2, 3, 4, 5
BLOCKLISTED = 6
RECENT = timedelta(days=2)
GRAB_ENDED = {"downloadFolderImported", "downloadFailed", "downloadIgnored"}
ATTEMPTS = 5
PAGE = 100
SILO_PAGE = 200
TIMEOUT = 60


class AppError(Exception):
    """An app could not be read."""


class App:
    def __init__(self, name, prefix, header="X-Api-Key", scheme=""):
        self.name = name.lower().replace("_", "-")
        self.url = os.environ.get(f"{name}_URL", "").rstrip("/") + prefix
        key = os.environ.get(f"{name}_API_KEY", "").strip()
        if self.url == prefix or not key or not key.isascii() or not key.isprintable():
            raise AppError(f"{name}_URL and {name}_API_KEY must be set")
        self.headers = {"Accept": "application/json", header: f"{scheme}{key}"}

    def get(self, path, attempts=ATTEMPTS, **params):
        query = f"?{urllib.parse.urlencode(params)}" if params else ""
        request = urllib.request.Request(f"{self.url}{path}{query}", headers=self.headers)
        for attempt in range(1, attempts + 1):
            try:
                with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                    return json.load(response)
            except urllib.error.HTTPError as error:
                if attempt == attempts or (error.code < 500 and error.code != 429):
                    raise AppError(f"{self.name} answered {error.code} to {path}") from None
            except (OSError, ValueError, http.client.HTTPException) as error:
                if attempt == attempts:
                    raise AppError(f"{self.name} gave no usable answer to {path}: {type(error).__name__}") from None
            time.sleep(15 * attempt)


class Part:
    """One movie or episode in one stage; a file part is settled by the Silo check."""

    def __init__(self, stage, since, reason="", file=None):
        self.stage, self.since, self.reason, self.file = stage, since, reason, file


class Item:
    """One requested movie or season."""

    def __init__(self, kind, title, season=None, app="", parts=(), closed=False):
        self.kind, self.title, self.season, self.app = kind, title, season, app
        self.parts, self.closed = list(parts), closed


def instant(value):
    if not value:
        return None
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def file_name(path):
    return path.replace("\\", "/").rpartition("/")[2]


def requests(seerr, now):
    """Yield (request, season, closed) for each open or just closed movie or season."""
    skip, seen = 0, set()
    while True:
        page = seerr.get("/request", take=PAGE, skip=skip, sort="added", filter="all")
        for request in page["results"]:
            status = request["status"]
            if status == DECLINED or request["media"]["status4k" if request["is4k"] else "status"] == BLOCKLISTED:
                continue
            seasons = request["seasons"] if request["type"] == "tv" else [None]
            for season in seasons:
                record = season or request
                closed = COMPLETED in (status, record["status"])
                if record["status"] == DECLINED or (closed and now - instant(record["updatedAt"]) > RECENT):
                    continue
                key = (request["type"], request["is4k"], request["media"]["tmdbId"], season and season["seasonNumber"])
                if key not in seen:
                    seen.add(key)
                    yield request, season and season["seasonNumber"], closed
        skip += PAGE
        if skip >= page["pageInfo"]["results"]:
            return


def open_grab(events):
    """Return when the newest grab was made, unless it was since imported or given up."""
    for event in sorted(events, key=lambda event: instant(event["date"]), reverse=True):
        if event["eventType"] == "grabbed":
            return instant(event["date"])
        if event["eventType"] in GRAB_ENDED:
            return None
    return None


def file_part(file):
    return Part(NOT_IN_SILO, instant(file["dateAdded"]), file=file_name(file["path"]))


def movie(request, arrs, queues, now):
    approved = instant(request["updatedAt"])
    found = [(arr, entry) for arr in arrs for entry in arr.get("/movie", tmdbId=request["media"]["tmdbId"])]
    if not found:
        return "", "", [Part(NOT_IN_ARR, approved, "seerr_failed" if request["status"] == FAILED else "unknown")]
    arr, entry = max(found, key=lambda pair: (bool(pair[1].get("movieFile")), pair[1]["monitored"]))
    if entry.get("movieFile"):
        part = file_part(entry["movieFile"])
    elif grabbed := open_grab(arr.get("/history/movie", movieId=entry["id"])):
        part = Part(GRABBED, grabbed, queues[arr.name].get(entry["id"], "not_in_queue"))
    elif not entry["monitored"]:
        part = Part(NOT_IN_ARR, approved, "not_monitored")
    else:
        dates = [instant(entry.get(field)) for field in ("digitalRelease", "physicalRelease")]
        released = min((date for date in dates if date and date <= now), default=None)
        if not entry["isAvailable"]:
            part = Part(NOT_RELEASED, approved)
        elif not released:
            part = Part(NOT_RELEASED, approved, "no_home_release_date")
        else:
            part = Part(NOT_GRABBED, max(approved, released))
    return entry["title"], arr.name, [part]


def season(request, number, arrs, queues, now):
    approved = instant(request["updatedAt"])
    tvdb = request["media"].get("tvdbId")
    found = [(arr, entry) for arr in arrs for entry in arr.get("/series", tvdbId=tvdb)] if tvdb else []
    if not found:
        reason = "seerr_failed" if request["status"] == FAILED else "unknown" if tvdb else "no_tvdb_id"
        return "", "", [Part(NOT_IN_ARR, approved, reason)]

    def wanted(entry):
        for one in entry["seasons"]:
            if one["seasonNumber"] == number:
                return entry["monitored"] and one["monitored"], one.get("statistics", {}).get("episodeFileCount", 0)
        return False, 0

    arr, entry = max(found, key=lambda pair: wanted(pair[1]))
    episodes = arr.get("/episode", seriesId=entry["id"], seasonNumber=number, includeEpisodeFile="true")
    history = defaultdict(list)
    for event in arr.get("/history/series", seriesId=entry["id"], seasonNumber=number):
        history[event["episodeId"]].append(event)
    parts, upcoming = [], False
    for episode in episodes:
        aired = instant(episode.get("airDateUtc"))
        if episode.get("episodeFile"):
            parts.append(file_part(episode["episodeFile"]))
        elif grabbed := open_grab(history[episode["id"]]):
            parts.append(Part(GRABBED, grabbed, queues[arr.name].get(episode["id"], "not_in_queue")))
        elif aired and aired <= now:
            monitored = entry["monitored"] and episode["monitored"]
            parts.append(Part(NOT_GRABBED if monitored else NOT_IN_ARR, max(approved, aired),
                              "" if monitored else "not_monitored"))
        elif entry["monitored"] and episode["monitored"]:
            upcoming = True
    if upcoming:
        parts.append(Part(NOT_RELEASED, approved))
    if not parts:
        parts.append(Part(NOT_IN_ARR, approved, "not_monitored" if episodes else "unknown_season"))
    return entry["title"], arr.name, parts


def queue(arr, field):
    """Map each queued movie or episode to what the download is doing."""
    states, page = {}, 1
    while True:
        answer = arr.get("/queue", page=page, pageSize=PAGE)
        for record in answer["records"]:
            states[record.get(field)] = record.get("trackedDownloadState") or record["status"]
        if page * PAGE >= answer["totalRecords"]:
            return states
        page += 1


def seerr_title(seerr, request):
    kind = request["type"]
    try:
        details = seerr.get(f"/{kind}/{request['media']['tmdbId']}", attempts=1)
    except AppError:
        return f"tmdb {request['media']['tmdbId']}"
    return details.get("title") or details.get("name") or f"tmdb {request['media']['tmdbId']}"


def silo_lacks(silo, kind, files):
    """Return the names in files, a map of name to import time, that Silo does not list."""
    missing = set(files)
    since = (min(files.values(), default=None) or datetime.now(timezone.utc)) - timedelta(days=1)
    recent = {"added_after": since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    for narrowed in (recent, {}):
        params = {"type": kind, "limit": SILO_PAGE, "include_file_paths": "true", **narrowed}
        while missing:
            page = silo.get("/admin/catalog/items", **params)
            for item in page["items"]:
                missing.difference_update(file_name(version.get("file_path", "")) for version in item["versions"])
            more = page.get("page") or {}
            if not more.get("has_more"):
                break
            params["cursor"] = more["next_cursor"]
    return missing


def settle(items, silo):
    for kind, listed in (("movie", "movie"), ("season", "episode")):
        parts = [part for item in items if item.kind == kind for part in item.parts if part.file]
        missing = silo_lacks(silo, listed, {part.file: part.since for part in parts})
        for part in parts:
            if part.file not in missing:
                part.stage = DONE


def report(item, now):
    """Return a log line for each late stage of the item, or else one for its earliest stage."""
    groups = defaultdict(list)
    for part in item.parts:
        groups[part.stage].append(part)
    lines = []
    for stage, parts in groups.items():
        first = min(parts, key=lambda part: part.since)
        hours = max(0.0, (now - first.since).total_seconds() / 3600)
        lines.append({"event": "request", "title": item.title, "kind": item.kind, "season": item.season, "app": item.app,
                      "stage": stage, "hours": round(hours, 1), "late": hours > LIMITS.get(stage, float("inf")),
                      "reason": first.reason, "parts": len(parts)})
    lines.sort(key=lambda line: STAGES.index(line["stage"]))
    return [line for line in lines if line["late"]] or lines[:1]


def main():
    started, now = time.monotonic(), datetime.now(timezone.utc)
    seerr = App("SEERR", "/api/v1")
    silo = App("SILO", "/api/v2", header="Authorization", scheme="Bearer ")
    if not silo.get("/admin/catalog/capabilities").get("item_file_paths"):
        raise AppError("SILO_API_KEY lacks the scope admin:catalog:paths")
    arrs = {name: App(name, "/api/v3") for name in (*MOVIES, *MOVIES_4K, *SERIES)}
    queues = {arr.name: queue(arr, "episodeId" if name in SERIES else "movieId") for name, arr in arrs.items()}
    items, broken = [], 0
    for request, number, closed in requests(seerr, now):
        kind = "movie" if number is None else "season"
        if request["status"] == PENDING:
            parts = [Part(WAITING, instant(request["createdAt"]))]
            items.append(Item(kind, seerr_title(seerr, request), number, parts=parts))
            continue
        try:
            if kind == "movie":
                names = MOVIES_4K if request["is4k"] else MOVIES
                title, app, parts = movie(request, [arrs[name] for name in names], queues, now)
            else:
                title, app, parts = season(request, number, [arrs[name] for name in SERIES], queues, now)
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            broken += 1
            print(json.dumps({"event": "error", "detail": f"tmdb {request['media']['tmdbId']}: {error!r}"}))
            continue
        if request["is4k"]:
            for part in parts:
                part.stage = DONE if part.file else part.stage
                part.file = None
        items.append(Item(kind, title or seerr_title(seerr, request), number, app, parts, closed))
    settle(items, silo)
    counts, listed, late = Counter(), 0, 0
    for item in sorted(items, key=lambda item: (item.title, item.season or 0)):
        if item.closed:
            item.parts = [part for part in item.parts if part.stage == NOT_IN_SILO]
        if not item.parts:
            continue
        lines = report(item, now)
        listed += 1
        late += lines[0]["late"]
        for line in lines:
            counts[line["stage"]] += 1
            if line["stage"] != DONE:
                print(json.dumps(line, ensure_ascii=False))
    print(json.dumps({"event": "summary", "items": listed, "late": late, "broken": broken,
                      "stages": {stage: counts[stage] for stage in STAGES}, "seconds": round(time.monotonic() - started, 1)}))
    if broken:
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except (AppError, AttributeError, KeyError, TypeError, ValueError) as error:
        print(json.dumps({"event": "error", "detail": str(error) if isinstance(error, AppError) else repr(error)}))
        sys.exit(1)
