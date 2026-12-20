#!/usr/bin/env python3
import concurrent.futures
import datetime
import fcntl
import json
import os
import re
import subprocess
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
from pathlib import Path

MEDIA = Path("/mnt/media")
FOLDER = ".sonarr-import"
INBOX = MEDIA / "musics" / FOLDER
STAGING = MEDIA / "downloads/sonarr/metube"
STAGING_SONARR = "/data/downloads/sonarr/metube"
CONFIG = Path.home() / ".config/metube-sonarr"
SUBNET = "172.18.0."
VIDEO = {".mp4", ".mkv", ".webm"}
UNFINISHED = re.compile(r"\.(temp|f\d+(-\d+)?)$")
SETTLE_SECONDS = 120
DRY = "--dry-run" in sys.argv


def log(msg):
    print(f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S} {msg}", flush=True)


def http(url, body=None, key=None, timeout=30):
    req = urllib.request.Request(url, None if body is None else json.dumps(body).encode())
    if body is not None:
        req.add_header("Content-Type", "application/json")
    if key:
        req.add_header("X-Api-Key", key)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def find(name, port):
    cache = CONFIG / f"{name.lower()}.ip"

    def probe(ip):
        try:
            page = http(f"http://{ip}:{port}/", timeout=3)
            return bool(re.search(rf"<title>(Login - )?{name}\b", page))
        except (OSError, ValueError):
            return False

    if cache.exists() and probe(cache.read_text().strip()):
        return f"http://{cache.read_text().strip()}:{port}"
    ips = [f"{SUBNET}{i}" for i in range(2, 255)]
    with concurrent.futures.ThreadPoolExecutor(64) as pool:
        for ip, ok in zip(ips, pool.map(probe, ips)):
            if ok:
                cache.write_text(ip)
                return f"http://{ip}:{port}"
    raise RuntimeError(f"{name} not found on {SUBNET}0/24:{port}")


def words(text):
    text = unicodedata.normalize("NFKD", unicodedata.normalize("NFKC", text))
    text = "".join(c for c in text if not unicodedata.combining(c)).casefold()
    return re.findall(r"[a-z0-9]+", re.sub(r"['\u2019]", "", text))


def probe_video(path):
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "stream=codec_type,height:stream_disposition=attached_pic:format=duration:format_tags=date",
         "-of", "json", str(path)],
        capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
    if r.returncode:
        return None
    info = json.loads(r.stdout)
    streams = info.get("streams", [])
    heights = [s["height"] for s in streams if s.get("codec_type") == "video"
               and s.get("height") and not s.get("disposition", {}).get("attached_pic")]
    if not heights or not any(s.get("codec_type") == "audio" for s in streams):
        return None
    try:
        date = datetime.datetime.strptime(info["format"].get("tags", {}).get("date", ""), "%Y%m%d").date()
    except ValueError:
        date = None
    return max(heights), float(info["format"]["duration"]) / 60, date


def match(title, minutes, date, series, episodes):
    got, prefix = words(title), words(re.sub(r"\(\d{4}\)$", "", series["title"]))
    if got[:len(prefix)] == prefix:
        got = got[len(prefix):]
    variants = [got]
    rest = got[1:] if got[:1] and got[0] in ("episode", "ep") else got
    if rest[:1] and rest[0].isdigit():
        variants.append(rest[1:])
    hits = [e for e in episodes if words(e["title"]) and words(e["title"]) in variants]
    if hits:
        return hits, "title"
    if date:
        def close(e):
            try:
                aired = datetime.date.fromisoformat(e.get("airDate") or "")
            except ValueError:
                return False
            return abs((aired - date).days) <= 1 and e.get("runtime") and abs(e["runtime"] - minutes) <= 2
        return [e for e in episodes if close(e)], "date and length"
    return [], ""


def file_by_date(show, video):
    info = probe_video(video)
    if not info or not info[2]:
        log(f"ERROR {video.name}: unreadable video or no upload date")
        return False
    date = info[2]
    target = MEDIA / "tv-shows" / show / f"Season {date.year}" / f"{show} - {date} - {video.name}"
    if target.exists():
        log(f"SKIP  {video.name}: {target} already exists")
        return True
    log(f"MATCH {video.name} -> {target}")
    if not DRY:
        target.parent.mkdir(parents=True, exist_ok=True)
        video.rename(target)
        tidy(video)
        log(f"DONE  {show} {date}")
    return True


def tidy(video):
    for f in video.parent.iterdir() if video.parent.exists() else []:
        if f.is_file() and (f.stem == video.stem or UNFINISHED.sub("", f.stem) == video.stem):
            f.unlink()
    if video.parent != INBOX and video.parent.exists() and not any(video.parent.iterdir()):
        video.parent.rmdir()


def retry_failed(metube, history):
    store = CONFIG / "retries.json"
    counts = json.loads(store.read_text()) if store.exists() else {}
    active = {i["url"] for i in history["queue"] + history["pending"]}
    for item in history["done"]:
        folder = item.get("folder") or ""
        if item["url"] in active:
            continue
        if item.get("status") != "error" or not folder.startswith(FOLDER + "/"):
            continue
        base = MEDIA / "musics" / folder
        if any(words(f.stem) == words(item["title"]) for f in base.rglob("*")
               if f.suffix in VIDEO and not UNFINISHED.search(f.stem)):
            continue
        if counts.get(item["url"], 0) >= 3 or imported(item["url"]):
            continue
        log(f"RETRY {item['title']}: {item.get('msg') or item.get('error') or 'download failed'}")
        if not DRY:
            counts[item["url"]] = counts.get(item["url"], 0) + 1
            store.write_text(json.dumps(counts))
            answer = json.loads(http(metube + "/retry", {"id": item["url"]}, timeout=60))
            if answer.get("status") != "ok":
                log(f"ERROR retry refused: {answer.get('msg')}")


def remember(history, folder, video):
    with open(CONFIG / "imported.txt", "a") as done:
        for item in history["done"]:
            if item.get("folder") == f"{FOLDER}/{folder}" and words(item["title"]) == words(video.stem):
                done.write(item["url"] + "\n")


def imported(url):
    done = CONFIG / "imported.txt"
    return done.exists() and url in done.read_text().splitlines()


def main():
    CONFIG.mkdir(parents=True, exist_ok=True)
    lock = open(CONFIG / "lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return 0
    if not os.path.ismount(MEDIA):
        log(f"ERROR {MEDIA} is not mounted")
        return 1
    folders = [d for d in INBOX.iterdir() if d.is_dir()] if INBOX.exists() else []
    now = time.time()
    videos = [(d, f) for d in folders for f in sorted(d.rglob("*"))
              if f.is_file() and f.suffix in VIDEO and not UNFINISHED.search(f.stem)
              and now - f.stat().st_mtime > SETTLE_SECONDS]
    metube = find("MeTube", 8081)
    history = json.loads(http(metube + "/history"))
    retry_failed(metube, history)
    if not videos:
        return 0

    key = (CONFIG / "api-key").read_text().strip()
    api = find("Sonarr", 8989) + "/api/v3"
    busy = {i.get("folder") for i in history["queue"] + history["pending"]}
    all_series = {s["tvdbId"]: s for s in json.loads(http(api + "/series", key=key))}
    failed = False

    for folder, video in videos:
        if f"{FOLDER}/{folder.name}" in busy:
            continue
        if not folder.name.isdigit():
            failed |= not file_by_date(folder.name, video)
            if not DRY and not video.exists():
                remember(history, folder.name, video)
            continue
        series = all_series.get(int(folder.name))
        if not series:
            log(f"WAIT  {video.name}: no series with TheTVDB id {folder.name} in Sonarr")
            continue
        info = probe_video(video)
        if not info:
            log(f"ERROR {video.name}: unreadable video")
            failed = True
            continue
        height, minutes, date = info
        episodes = json.loads(http(f"{api}/episode?seriesId={series['id']}", key=key))
        hits, how = match(video.stem, minutes, date, series, episodes)
        if len(hits) != 1:
            log(f"WAIT  {video.name}: {len(hits)} matching episodes in {series['title']}")
            continue
        ep = hits[0]
        code = f"S{ep['seasonNumber']:02d}E{ep['episodeNumber']:02d}"
        if ep["hasFile"]:
            log(f"SKIP  {video.name}: {code} already has a file in Sonarr")
            continue
        log(f"MATCH {video.name} -> {series['title']} {code} {ep['title']} (by {how})")
        if DRY:
            continue

        res = min((r for r in (480, 720, 1080, 2160) if r >= height), default=2160)
        name = ".".join(words(series["title"])) + f".{code}.{res}p.WEB-DL{video.suffix}"
        STAGING.mkdir(parents=True, exist_ok=True)
        staged = STAGING / name
        if staged.exists():
            log(f"ERROR {staged} already exists")
            failed = True
            continue
        video.rename(staged)
        try:
            query = urllib.parse.urlencode({"folder": STAGING_SONARR, "filterExistingFiles": "true"})
            listed = json.loads(http(f"{api}/manualimport?{query}", key=key, timeout=60))
            item = next(i for i in listed if i["path"].endswith("/" + name))
            cmd = json.loads(http(api + "/command", {
                "name": "ManualImport", "importMode": "move",
                "files": [{"path": item["path"], "seriesId": series["id"], "episodeIds": [ep["id"]],
                           "quality": item["quality"], "languages": [series["originalLanguage"]],
                           "releaseGroup": "", "indexerFlags": 0, "releaseType": "singleEpisode"}]}, key=key))
            for _ in range(60):
                time.sleep(2)
                if json.loads(http(f"{api}/command/{cmd['id']}", key=key))["status"] in ("completed", "failed", "aborted"):
                    break
            if not json.loads(http(f"{api}/episode/{ep['id']}", key=key))["hasFile"]:
                raise RuntimeError("Sonarr did not import the file")
        except Exception as e:
            failed = True
            log(f"ERROR {video.name}: {e!r}")
            if staged.exists():
                staged.rename(video)
            continue
        tidy(video)
        remember(history, folder.name, video)
        log(f"DONE  {series['title']} {code}")
    return int(failed)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        log(f"ERROR {e!r}")
        sys.exit(1)
