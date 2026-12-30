"""Offline tests for the request tracker: one case per stage, on made-up answers."""
import contextlib
import importlib.util
import io
import json
import os
import pathlib
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "kubernetes/apps/media/request-tracker/app/resources/tracker.py"
spec = importlib.util.spec_from_file_location("tracker", SCRIPT)
tracker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tracker)

NOW = datetime.now(timezone.utc)


def ago(hours):
    return (NOW - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def request(kind="movie", status=2, tmdb=1, hours=10, seasons=None, **more):
    return {"type": kind, "status": status, "is4k": False, "createdAt": ago(hours), "updatedAt": ago(hours),
            "media": {"tmdbId": tmdb, "tvdbId": 70 + tmdb, "status": 3, "status4k": 1},
            "seasons": [{"seasonNumber": number, "status": state, "updatedAt": ago(hours)}
                        for number, state in (seasons or {}).items()], **more}


def film(**more):
    return {"id": 5, "title": "Film", "monitored": True, "isAvailable": True, "digitalRelease": ago(2000), **more}


def show(monitored=True):
    return {"id": 8, "title": "Show", "monitored": True, "seasons": [{"seasonNumber": 1, "monitored": monitored}]}


def episode(number, aired=500, imported=None, monitored=True):
    entry = {"id": number, "monitored": monitored, "airDateUtc": ago(aired)}
    if imported is not None:
        entry["episodeFile"] = {"path": f"/tv/Show/Season 01/Show S01E{number:02}.mkv", "dateAdded": ago(imported)}
    return entry


def event(kind, hours, target=1):
    return {"eventType": kind, "date": ago(hours), "episodeId": target}


class World:
    """Answers every app's calls from plain data."""

    def __init__(self, requests=(), movies=None, shows=None, episodes=(), history=(), queue=(), silo=(), old_silo=()):
        self.requests, self.movies, self.shows = list(requests), movies or {}, shows or {}
        self.episodes, self.history, self.queue = list(episodes), list(history), list(queue)
        self.silo, self.old_silo = list(silo), list(old_silo)
        self.paths_allowed = True

    def answer(self, app, path, params):
        if app == "seerr":
            if path == "/request":
                chosen = self.requests[params["skip"]:params["skip"] + params["take"]]
                return {"results": chosen, "pageInfo": {"results": len(self.requests)}}
            return {"title": "Asked film"} if path.startswith("/movie") else {"name": "Asked show"}
        if path == "/admin/catalog/capabilities":
            return {"item_file_paths": self.paths_allowed}
        if app == "silo":
            names = self.silo if "added_after" in params else self.silo + self.old_silo
            start = int(params.get("cursor", 0))
            more = start + 1 < len(names)
            return {"items": [{"versions": [{"file_path": f"/media/x/{name}"}]} for name in names[start:start + 1]],
                    "page": {"has_more": more, "next_cursor": str(start + 1)}}
        if path == "/queue":
            return {"records": self.queue if app in ("radarr", "sonarr") else [], "totalRecords": len(self.queue)}
        if path == "/movie":
            return self.movies.get(app, [])
        if path == "/series":
            return self.shows.get(app, [])
        return self.episodes if path == "/episode" else self.history


def run(world):
    names = ("SEERR", "SILO", *tracker.MOVIES, *tracker.MOVIES_4K, *tracker.SERIES)
    env = {f"{name}_{part}": f"http://{name.lower()}" for name in names for part in ("URL", "API_KEY")}
    out, code = io.StringIO(), 0
    with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out), mock.patch.object(
            tracker.App, "get", lambda app, path, attempts=0, **params: world.answer(app.name, path, params)):
        try:
            tracker.main()
        except SystemExit as stop:
            code = stop.code
    lines = [json.loads(line) for line in out.getvalue().splitlines()]
    return [line for line in lines if line["event"] == "request"], lines[-1], code


class Stages(unittest.TestCase):
    def one(self, world):
        lines, summary, code = run(world)
        self.assertEqual((len(lines), code), (1, 0), lines)
        self.assertEqual(summary["stages"][lines[0]["stage"]], 1)
        return lines[0]

    def check(self, line, stage, hours, late, reason=""):
        self.assertEqual((line["stage"], line["late"], line["reason"]), (stage, late, reason))
        self.assertAlmostEqual(line["hours"], hours, delta=0.2)

    def test_waiting_for_approval_is_never_late(self):
        line = self.one(World([request(status=1, hours=900)]))
        self.check(line, "waiting_for_approval", 900, False)
        self.assertEqual(line["title"], "Asked film")

    def test_movie_no_arr_knows(self):
        self.check(self.one(World([request(hours=3)])), "not_in_arr", 3, True, "unknown")

    def test_request_seerr_could_not_send(self):
        self.check(self.one(World([request(status=4, hours=3)])), "not_in_arr", 3, True, "seerr_failed")

    def test_movie_not_monitored(self):
        world = World([request()], {"radarr": [film(monitored=False)]})
        self.check(self.one(world), "not_in_arr", 10, True, "not_monitored")

    def test_movie_not_released_is_never_late(self):
        world = World([request(hours=9000)], {"radarr": [film(isAvailable=False)]})
        self.check(self.one(world), "not_released", 9000, False)

    def test_movie_without_a_home_release_date_is_never_late(self):
        world = World([request(hours=9000)], {"radarr": [film(digitalRelease=None, physicalRelease=ago(-50))]})
        self.check(self.one(world), "not_released", 9000, False, "no_home_release_date")

    def test_movie_not_grabbed_counts_from_its_release(self):
        world = World([request(hours=9000)], {"radarr": [film(digitalRelease=ago(200), physicalRelease=ago(-50))]})
        self.check(self.one(world), "not_grabbed", 200, True)

    def test_movie_not_grabbed_counts_from_a_later_request(self):
        self.check(self.one(World([request(hours=20)], {"radarr": [film()]})), "not_grabbed", 20, False)

    def test_movie_grabbed_says_what_the_download_does(self):
        world = World([request(hours=90)], {"radarr": [film()]}, history=[event("grabbed", 30)],
                      queue=[{"movieId": 5, "trackedDownloadState": "importBlocked", "status": "completed"}])
        self.check(self.one(world), "grabbed", 30, True, "importBlocked")

    def test_failed_grab_counts_as_not_grabbed(self):
        world = World([request(hours=90)], {"radarr": [film()]},
                      history=[event("downloadFailed", 20), event("grabbed", 30)])
        self.check(self.one(world), "not_grabbed", 90, False)

    def test_movie_silo_lacks(self):
        files = {"path": "/movies/Film/Film.mkv", "dateAdded": ago(5)}
        world = World([request()], {"radarr-anime": [film(movieFile=files)]}, silo=["Other.mkv", "Else.mkv"])
        line = self.one(world)
        self.check(line, "not_in_silo", 5, True)
        self.assertEqual(line["app"], "radarr-anime")

    def test_upgraded_movie_is_found_among_older_titles(self):
        files = {"path": "/movies/Film/Film.mkv", "dateAdded": ago(5)}
        world = World([request()], {"radarr": [film(movieFile=files)]}, silo=["Other.mkv"], old_silo=["Film.mkv"])
        lines, summary, _ = run(world)
        self.assertEqual((lines, summary["stages"]["in_silo"]), ([], 1))

    def test_4k_season_ends_at_the_import(self):
        world = World([request("tv", is4k=True, seasons={1: 2})], shows={"sonarr": [show()]}, episodes=[episode(1, imported=9)])
        lines, summary, _ = run(world)
        self.assertEqual((lines, summary["stages"]["in_silo"]), ([], 1))

    def test_4k_movie_ends_at_the_import(self):
        files = {"path": "/4k/Film.mkv", "dateAdded": ago(5)}
        world = World([request(is4k=True)], {"radarr-4k": [film(movieFile=files)]})
        lines, summary, _ = run(world)
        self.assertEqual((lines, summary["stages"]["in_silo"]), ([], 1))

    def test_season_reports_the_late_stage_first(self):
        world = World([request("tv", hours=100, seasons={1: 2})], shows={"sonarr": [show()]},
                      episodes=[episode(1, imported=9), episode(2, imported=9), episode(3, aired=50), episode(4, aired=-90)],
                      silo=["Show S01E01.mkv"])
        line = self.one(world)
        self.check(line, "not_in_silo", 9, True)
        self.assertEqual((line["title"], line["season"], line["parts"]), ("Show", 1, 1))

    def test_an_episode_nobody_can_find_does_not_hide_a_fault(self):
        world = World([request("tv", hours=900, seasons={1: 2})], shows={"sonarr": [show()]},
                      episodes=[episode(1, aired=800), episode(2, imported=6)])
        lines, summary, _ = run(world)
        self.assertEqual([(line["stage"], line["late"]) for line in lines], [("not_grabbed", True), ("not_in_silo", True)])
        self.assertEqual((summary["items"], summary["late"]), (1, 1))

    def test_a_missing_episode_sonarr_ignores_keeps_the_season_open(self):
        world = World([request("tv", hours=100, seasons={1: 2})], shows={"sonarr": [show()]},
                      episodes=[episode(1, imported=9), episode(2, aired=30, monitored=False)], silo=["Show S01E01.mkv"])
        self.check(self.one(world), "not_in_arr", 30, True, "not_monitored")

    def test_season_grab_is_judged_per_episode(self):
        world = World([request("tv", hours=100, seasons={1: 2})], shows={"sonarr": [show()]},
                      episodes=[episode(1, imported=9), episode(2)], silo=["Show S01E01.mkv"],
                      history=[event("grabbed", 12, 2), event("downloadFolderImported", 9, 1)])
        self.check(self.one(world), "grabbed", 12, False, "not_in_queue")

    def test_season_waiting_for_its_next_episode(self):
        world = World([request("tv", hours=100, seasons={1: 2})], shows={"sonarr": [show()]},
                      episodes=[episode(1, imported=9), episode(2, aired=-90)], silo=["Show S01E01.mkv"])
        self.check(self.one(world), "not_released", 100, False)

    def test_season_not_monitored(self):
        world = World([request("tv", seasons={1: 2})], shows={"sonarr": [show(False)]},
                      episodes=[episode(1, monitored=False)])
        self.check(self.one(world), "not_in_arr", 10, True, "not_monitored")

    def test_season_without_episodes_in_sonarr(self):
        self.check(self.one(World([request("tv", seasons={1: 2})], shows={"sonarr": [show()]})),
                   "not_in_arr", 10, True, "unknown_season")

    def test_the_sonarr_that_holds_the_files_breaks_a_tie(self):
        holder = show()
        holder["seasons"][0]["statistics"] = {"episodeFileCount": 1}
        world = World([request("tv", seasons={1: 2})], shows={"sonarr": [show()], "sonarr-anime": [holder]},
                      episodes=[episode(1)])
        self.assertEqual(self.one(world)["app"], "sonarr-anime")

    def test_the_sonarr_that_monitors_the_season_is_used(self):
        world = World([request("tv", seasons={1: 2})], shows={"sonarr": [show(False)], "sonarr-anime": [show()]},
                      episodes=[episode(1)])
        self.assertEqual(self.one(world)["app"], "sonarr-anime")


class Requests(unittest.TestCase):
    def test_closed_requests_are_listed_only_when_silo_lacks_the_file(self):
        files = {"path": "/movies/Film/Film.mkv", "dateAdded": ago(5)}
        world = World([request(status=5)], {"radarr": [film(movieFile=files)]})
        lines, _, _ = run(world)
        self.assertEqual([line["stage"] for line in lines], ["not_in_silo"])
        world.silo = ["Film.mkv"]
        lines, summary, _ = run(world)
        self.assertEqual((lines, summary["items"]), ([], 0))

    def test_old_closed_declined_and_blocklisted_requests_are_left_out(self):
        blocked = request(tmdb=3)
        blocked["media"]["status"] = 6
        unlisted = film(movieFile={"path": "/m/Film (2026).mkv", "dateAdded": ago(60)})
        lines, summary, _ = run(World([request(status=5, hours=60), request(status=3, tmdb=2), blocked],
                                      {"radarr": [unlisted]}))
        self.assertEqual((lines, summary["items"]), ([], 0))

    def test_every_page_is_read_and_repeats_are_dropped(self):
        world = World([request(tmdb=number // 2) for number in range(230)])
        self.assertEqual(run(world)[1]["items"], 115)

    def test_closed_season_of_an_open_request_is_left_out(self):
        world = World([request("tv", hours=100, seasons={1: 5, 2: 2})], shows={"sonarr": [show()]},
                      episodes=[episode(1, imported=9)])
        self.assertEqual([line["season"] for line in run(world)[0]], [2])


class Failures(unittest.TestCase):
    def test_an_odd_answer_is_reported_and_the_rest_still_runs(self):
        world = World([request(tmdb=1), request("tv", tmdb=2, seasons={1: 2})], {"radarr": [{"id": 5}]})
        lines, summary, code = run(world)
        self.assertEqual((len(lines), summary["broken"], code), (1, 1, 1))

    def test_an_answer_that_fails_ends_the_run_without_the_key(self):
        app_env = {"SEERR_URL": "http://seerr", "SEERR_API_KEY": "abc123"}
        with mock.patch.dict(os.environ, app_env), mock.patch.object(tracker.time, "sleep"), \
                mock.patch.object(tracker.urllib.request, "urlopen", side_effect=OSError("abc123")) as urlopen:
            with self.assertRaises(tracker.AppError) as caught:
                tracker.App("SEERR", "/api/v1").get("/request", take=1)
        self.assertEqual(urlopen.call_count, 5)
        self.assertNotIn("abc123", str(caught.exception))

    def test_a_refused_key_ends_the_run_at_once_and_a_server_error_is_retried(self):
        app_env = {"SEERR_URL": "http://seerr", "SEERR_API_KEY": "abc123"}
        for status, calls in ((401, 1), (403, 1), (429, 5), (500, 5)):
            refusal = urllib.error.HTTPError("http://seerr", status, "no", None, None)
            with self.subTest(status), mock.patch.dict(os.environ, app_env), \
                    mock.patch.object(tracker.time, "sleep"), \
                    mock.patch.object(tracker.urllib.request, "urlopen", side_effect=refusal) as urlopen:
                with self.assertRaisesRegex(tracker.AppError, f"^seerr answered {status} to /request$"):
                    tracker.App("SEERR", "/api/v1").get("/request", take=1)
                self.assertEqual(urlopen.call_count, calls)

    def test_a_silo_key_without_file_paths_ends_the_run(self):
        world = World([request()])
        world.paths_allowed = False
        with self.assertRaisesRegex(tracker.AppError, "admin:catalog:paths"):
            run(world)

    def test_a_missing_key_is_named(self):
        with mock.patch.dict(os.environ, {"SILO_URL": "http://silo", "SILO_API_KEY": ""}):
            with self.assertRaisesRegex(tracker.AppError, "SILO_API_KEY"):
                tracker.App("SILO", "/api/v2")


if __name__ == "__main__":
    unittest.main()
