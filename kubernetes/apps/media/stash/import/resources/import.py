#!/usr/bin/env python3
"""Scan the Stash inbox folder and report which new files have a trustworthy match.

Reads STASH_URL and INBOX (a folder inside a Stash library path). Looks each
unmatched inbox scene up on every configured stash-box, judges the result, and
sets one of three tags on the scene: "Import: ready", "Import: check" or
"Import: no match". The tag goes again once the scene is matched, organised or
moved out. Nothing else on a scene is changed and no match is saved.
The reason for each verdict goes to the log. Exits 1 when Stash cannot be
reached, refuses a request, or the scan fails.
"""
import json
import os
import statistics
import sys
import time
import urllib.error
import urllib.request

URL = os.environ.get("STASH_URL", "").rstrip("/")
INBOX = os.environ.get("INBOX", "/data/inbox").rstrip("/")
ATTEMPTS = 3
BATCH = 10
REQUEST_TIMEOUT = 120
READY, CHECK, NONE = "Import: ready", "Import: check", "Import: no match"

SCENES = """query($filter: SceneFilterType!) {
  findScenes(scene_filter: $filter, filter: {per_page: -1, sort: "path"}) {
    scenes { id organized stash_ids { endpoint } tags { id name }
      files { path duration fingerprints { type value } } }
  }
}"""
LOOKUP = """query($source: ScraperSourceInput!, $input: ScrapeMultiScenesInput!) {
  scrapeMultiScenes(source: $source, input: $input) {
    title date duration remote_site_id
    studio { name aliases parent { name } } performers { name aliases }
    fingerprints { algorithm hash duration }
  }
}"""


def call(query, variables=None):
    body = json.dumps({"query": query, "variables": variables or {}}).encode()
    request = urllib.request.Request(f"{URL}/graphql", data=body, headers={"Content-Type": "application/json"})
    for attempt in range(1, ATTEMPTS + 1):
        try:
            with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
                result = json.load(response)
        except urllib.error.HTTPError as error:
            if error.code < 500 and error.code != 429 or attempt == ATTEMPTS:
                sys.exit(f"Stash answered HTTP {error.code}: {error.read().decode(errors='replace')[:300]}")
        except OSError as error:
            if attempt == ATTEMPTS:
                sys.exit(f"cannot reach Stash: {error}")
        else:
            if result.get("errors"):
                sys.exit(f"Stash refused a request: {result['errors'][0].get('message', '')[:300]}")
            return result["data"]
        time.sleep(10 * attempt)


def plain(text):
    return "".join(ch for ch in (text or "").lower() if ch.isalnum())


def names_of(match):
    studio = match.get("studio") or {}
    people = match.get("performers") or []
    names = [studio.get("name"), (studio.get("parent") or {}).get("name"), *(p["name"] for p in people)]
    for owner in [studio, *people]:
        names += (owner.get("aliases") or "").split(",")
    return {plain(name) for name in names if plain(name)}


def folder_hints(path):
    relative = path[len(INBOX):].strip("/").split("/")[:-1]
    return [part for part in relative if plain(part)]


def doubts_about(scene, match):
    """Reasons not to trust one match, empty when there are none."""
    file = scene["files"][0]
    own = {(f["type"].lower(), f["value"].lower()) for f in file["fingerprints"]}
    prints = match.get("fingerprints") or []
    shared = {f["algorithm"].lower() for f in prints if (f["algorithm"].lower(), f["hash"].lower()) in own}
    lengths = [f["duration"] for f in prints if f.get("duration")]
    length = statistics.median(lengths) if lengths else match.get("duration")
    doubts = []
    if not shared:
        doubts.append("similar picture only, no exact fingerprint")
    if not length:
        doubts.append("the site gives no length")
    elif abs(file["duration"] - length) > max(5, length * 0.02):
        doubts.append(f"length {file['duration']:.0f}s, site says {length:.0f}s")
    known = names_of(match)
    for hint in folder_hints(file["path"]):
        if not any(plain(hint) in name or name in plain(hint) for name in known if len(name) > 2):
            doubts.append(f"folder '{hint}' fits no studio or performer of the match")
    return doubts


def judge(scene, found):
    """Return (tag, reasons) from {site: [matches]}."""
    hits = {site: matches for site, matches in found.items() if matches}
    if not hits:
        return NONE, []
    reasons = []
    for site, matches in hits.items():
        if len({m["remote_site_id"] for m in matches}) > 1:
            reasons.append(f"{site}: {len(matches)} different matches")
        reasons += [f"{site}: {doubt}" for doubt in doubts_about(scene, matches[0])]
    if len(hits) > 1:
        titles = {plain(matches[0].get("title")) for matches in hits.values()}
        dates = {matches[0].get("date") for matches in hits.values()}
        if len(titles) > 1 and len(dates) > 1:
            reasons.append("the sites disagree on title and date")
    return (CHECK if reasons else READY), reasons


def scan():
    folders = call("query($p: String!) { directory(path: $p) { directories } }", {"p": os.path.dirname(INBOX)})
    if INBOX not in folders["directory"]["directories"]:
        print(f"{INBOX} does not exist, nothing to do")
        return False
    job = call("mutation($i: ScanMetadataInput!) { metadataScan(input: $i) }", {"i": {
        "paths": [INBOX], "scanGenerateCovers": True, "scanGeneratePhashes": True,
        "scanGeneratePreviews": True, "scanGenerateSprites": True}})["metadataScan"]
    while True:
        state = call("query($i: FindJobInput!) { findJob(input: $i) { status error } }", {"i": {"id": job}})["findJob"]
        if state is None:
            sys.exit("Stash lost the scan job, it probably restarted")
        if state["status"] == "FINISHED":
            return True
        if state["status"] in ("CANCELLED", "FAILED"):
            sys.exit(f"the scan ended as {state['status']}: {state.get('error') or 'no reason given'}")
        time.sleep(5)


def lookup(scenes):
    boxes = call("{ configuration { general { stashBoxes { endpoint } } } }")
    found = {scene["id"]: {} for scene in scenes}
    for box in boxes["configuration"]["general"]["stashBoxes"]:
        for start in range(0, len(scenes), BATCH):
            part = scenes[start:start + BATCH]
            results = call(LOOKUP, {"source": {"stash_box_endpoint": box["endpoint"]},
                                    "input": {"scene_ids": [scene["id"] for scene in part]}})["scrapeMultiScenes"]
            for scene, matches in zip(part, results, strict=True):
                found[scene["id"]][box["endpoint"]] = matches
    return found


def tag_ids():
    tags = call("{ findTags(tag_filter: {name: {value: \"Import: \", modifier: INCLUDES}}, filter: {per_page: -1}) "
                "{ tags { id name } } }")["findTags"]["tags"]
    ids = {tag["name"]: tag["id"] for tag in tags}
    for name in (READY, CHECK, NONE):
        if name not in ids:
            ids[name] = call("mutation($i: TagCreateInput!) { tagCreate(input: $i) { id } }",
                             {"i": {"name": name, "ignore_auto_tag": True}})["tagCreate"]["id"]
    return {name: ids[name] for name in (READY, CHECK, NONE)}


def set_tag(ids, scenes, name, mode):
    if scenes:
        call("mutation($i: BulkSceneUpdateInput!) { bulkSceneUpdate(input: $i) { id } }",
             {"i": {"ids": scenes, "tag_ids": {"ids": [ids[name]], "mode": mode}}})


def scenes_where(scene_filter):
    return call(SCENES, {"filter": scene_filter})["findScenes"]["scenes"]


def in_inbox(file):
    return file["path"].startswith(f"{INBOX}/")


def is_pending(scene):
    return bool(scene["files"]) and in_inbox(scene["files"][0]) and not scene["organized"] and not scene["stash_ids"]


def main():
    if not URL:
        sys.exit("STASH_URL is not set")
    if not scan():
        return
    ids = tag_ids()
    present = scenes_where({"path": {"value": f"{INBOX}/", "modifier": "INCLUDES"}})
    tagged = scenes_where({"tags": {"value": list(ids.values()), "modifier": "INCLUDES"}})
    for scene in present:
        for file in scene["files"][1:]:
            if in_inbox(file):
                print(json.dumps({"scene": scene["id"], "verdict": "duplicate", "file": file["path"],
                                  "same_as": scene["files"][0]["path"]}, ensure_ascii=False))
    pending = [scene for scene in present if is_pending(scene)]
    found = lookup(pending)
    verdicts = {name: set() for name in ids}
    for scene in pending:
        verdict, reasons = judge(scene, found[scene["id"]])
        verdicts[verdict].add(scene["id"])
        best = next((matches[0] for matches in found[scene["id"]].values() if matches), {})
        print(json.dumps({"scene": scene["id"], "verdict": verdict, "file": scene["files"][0]["path"],
                          "match": best.get("title"), "reasons": reasons}, ensure_ascii=False))
    for name, wanted in verdicts.items():
        has = {scene["id"] for scene in tagged if any(tag["id"] == ids[name] for tag in scene["tags"])}
        set_tag(ids, sorted(wanted - has), name, "ADD")
        set_tag(ids, sorted(has - wanted), name, "REMOVE")
    print(", ".join(f"{name}: {len(wanted)}" for name, wanted in verdicts.items()))


if __name__ == "__main__":
    main()
