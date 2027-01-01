#!/usr/bin/env python3
import concurrent.futures
import datetime
import fcntl
import html
import json
import os
import re
import subprocess
import sys
import time
import unicodedata
import urllib.error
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


YT_HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131 Safari/537.36",
              "Accept-Language": "fr-FR,fr;q=0.9", "Cookie": "SOCS=CAI"}


def fetch(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers=YT_HEADERS), timeout=30) as r:
        return r.read()


def save(url, dest):
    data = fetch(url)
    tmp = dest.with_name(dest.name + ".part")
    tmp.write_bytes(data)
    tmp.rename(dest)


def tags(video):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format_tags=comment,purl,title",
                        "-of", "json", str(video)],
                       capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
    return json.loads(r.stdout or "{}").get("format", {}).get("tags", {})


def youtube_id(video):
    t = tags(video)
    m = re.search(r"(?:v=|youtu\.be/|/shorts/)([\w-]{11})", f"{t.get('comment', '')} {t.get('purl', '')}")
    return m.group(1) if m else None


PLEX = "http://127.0.0.1:32400"
PLEX_TV = ("/mnt/media/tv-shows/", "/data/tv/")
PENDING = CONFIG / "plex-titles.json"
PENDING_DAYS = 3
CHANNELS = CONFIG / "channels.json"
ABOUT_REFRESH_HOURS = 24


def load_channels():
    data = json.loads(CHANNELS.read_text()) if CHANNELS.exists() else {}
    return {k: v if isinstance(v, dict) else {"about": v} for k, v in data.items()}


def save_channels(channels):
    tmp = CHANNELS.with_name(CHANNELS.name + ".part")
    tmp.write_text(json.dumps(channels, ensure_ascii=False, indent=1))
    tmp.rename(CHANNELS)


def channel_id(vid):
    page = fetch(f"https://www.youtube.com/watch?v={vid}").decode("utf-8", "replace")
    return re.search(r'"channelId":"(UC[\w-]{22})"', page).group(1)


def channel_page(cid):
    return fetch(f"https://www.youtube.com/channel/{cid}").decode("utf-8", "replace")


def channel_images(page):
    avatar = re.search(r'<meta property="og:image" content="([^"]+)"', page)
    banner = re.search(r'"banner":\{"imageBannerViewModel":\{"image":\{"sources":\[(.*?)\]', page)
    banner = re.findall(r'"url":"([^"]+)"', banner.group(1)) if banner else []
    return (avatar.group(1) if avatar else None), (banner[-1] if banner else None)


def sync_image(url, dests):
    data, changed = fetch(url), False
    for dest in dests:
        if dest.exists() and dest.read_bytes() == data:
            continue
        tmp = dest.with_name(dest.name + ".part")
        tmp.write_bytes(data)
        tmp.rename(dest)
        changed = True
    return changed


def channel_about(page):
    about = re.search(r'<meta property="og:description" content="([^"]*)"', page)
    return html.unescape(about.group(1)).strip() if about else None


def set_summary(section, show, about, name):
    meta = plex(f"/library/metadata/{show}").get("Metadata", [{}])[0]
    if meta.get("summary", "").strip() != about:
        plex(f"/library/sections/{section}/all", "PUT", type=2, id=show,
             **{"summary.value": about, "summary.locked": 1})
        log(f"ABOUT {name}: channel description set")


def set_name(section, show, name):
    meta = plex(f"/library/metadata/{show}").get("Metadata", [{}])[0]
    if any(f.get("name") == "title" and f.get("locked") for f in meta.get("Field", [])):
        return
    plex(f"/library/sections/{section}/all", "PUT", type=2, id=show,
         **{"title.value": name, "title.locked": 1, "titleSort.value": name, "titleSort.locked": 1})
    log(f"NAME  {name}: show name set (was {meta.get('title')})")


def plex(endpoint, method="GET", **params):
    token = (CONFIG / "plex-token").read_text().strip()
    url = f"{PLEX}{endpoint}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, method=method,
                                 headers={"X-Plex-Token": token, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        body = r.read()
    return json.loads(body).get("MediaContainer", {}) if body.strip().startswith(b"{") else {}


def plex_section():
    for d in plex("/library/sections").get("Directory", []):
        if any(l["path"].rstrip("/") + "/" == PLEX_TV[1] for l in d.get("Location", [])):
            return d["key"]
    raise RuntimeError(f"no Plex library for {PLEX_TV[1]}")


def queue_title(target, title):
    pending = json.loads(PENDING.read_text()) if PENDING.exists() else {}
    pending[str(target)] = {"title": title, "since": time.time()}
    PENDING.write_text(json.dumps(pending, ensure_ascii=False, indent=1))
    try:
        folder = PLEX_TV[1] + str(target.parent.parent)[len(PLEX_TV[0]):]
        plex(f"/library/sections/{plex_section()}/refresh", path=folder)
    except Exception as e:
        log(f"WARN  Plex scan request failed: {e!r}")


def apply_titles():
    if not PENDING.exists() or not (CONFIG / "plex-token").exists():
        return
    pending = json.loads(PENDING.read_text())
    if not pending:
        return
    section = plex_section()
    recent = plex(f"/library/sections/{section}/all", type=4, sort="addedAt:desc",
                  **{"X-Plex-Container-Start": 0, "X-Plex-Container-Size": 500}).get("Metadata", [])
    by_file = {p.get("file"): ep for ep in recent for m in ep.get("Media", []) for p in m.get("Part", [])}
    unmatched, described = set(), set()
    channels = load_channels()
    for path, item in list(pending.items()):
        target = Path(path)
        ep = by_file.get(PLEX_TV[1] + path[len(PLEX_TV[0]):])
        if not ep:
            if not target.exists() or time.time() - item["since"] > PENDING_DAYS * 86400:
                log(f"WARN  {target.name}: not found in Plex, title not set")
                del pending[path]
            continue
        show = ep["grandparentRatingKey"]
        if show in unmatched:
            continue
        guid = plex(f"/library/metadata/{show}").get("Metadata", [{}])[0].get("guid", "")
        if not guid.startswith(("local://", "tv.plex.agents.none://")):
            plex(f"/library/metadata/{show}/unmatch", "PUT")
            plex(f"/library/metadata/{show}/refresh", "PUT", force=1)
            log(f"MATCH {target.parent.parent.name}: removed Plex match {guid}")
            unmatched.add(show)
            continue
        if show not in described:
            set_name(section, show, target.parent.parent.name)
            entry = channels.get(str(target.parent.parent))
            if entry:
                entry["plex"] = show
                if entry.get("about"):
                    set_summary(section, show, entry["about"], target.parent.parent.name)
            described.add(show)
        if ep.get("title") != item["title"]:
            plex(f"/library/sections/{section}/all", "PUT", type=4, id=ep["ratingKey"],
                 **{"title.value": item["title"], "title.locked": 1})
            log(f"TITLE {target.parent.parent.name}: {item['title']}")
        del pending[path]
    PENDING.write_text(json.dumps(pending, ensure_ascii=False, indent=1))
    if described:
        save_channels(channels)


def find_show(section, show_dir):
    prefix = PLEX_TV[1] + str(show_dir)[len(PLEX_TV[0]):] + "/"
    in_dir = lambda ep: any(p.get("file", "").startswith(prefix)
                            for m in ep.get("Media", []) for p in m.get("Part", []))
    for s in plex(f"/library/sections/{section}/all", type=2, title=show_dir.name).get("Metadata", []):
        if any(map(in_dir, plex(f"/library/metadata/{s['ratingKey']}/allLeaves").get("Metadata", []))):
            return s["ratingKey"]
    recent = plex(f"/library/sections/{section}/all", type=4, sort="addedAt:desc",
                  **{"X-Plex-Container-Start": 0, "X-Plex-Container-Size": 2000}).get("Metadata", [])
    return next((ep["grandparentRatingKey"] for ep in recent if in_dir(ep)), None)


def refresh_channels():
    channels = load_channels()
    if not channels or not (CONFIG / "plex-token").exists():
        return
    section, now, changed = plex_section(), time.time(), False
    for folder, entry in list(channels.items()):
        show_dir = Path(folder)
        if not show_dir.is_dir():
            del channels[folder]
            changed = True
            continue
        if now - entry.get("checked", 0) < ABOUT_REFRESH_HOURS * 3600:
            continue
        entry["checked"], changed = now, True
        try:
            if not entry.get("cid"):
                vid = next(filter(None, map(youtube_id, sorted(show_dir.glob("Season */*.mp4")))), None)
                if not vid:
                    raise RuntimeError("no YouTube id in any episode")
                entry["cid"] = channel_id(vid)
            page = channel_page(entry["cid"])
            about = channel_about(page)
            images = False
            avatar, banner = channel_images(page)
            if about is None and not avatar:
                raise RuntimeError("unreadable channel page")
            try:
                if avatar:
                    seasons = [d / "poster.jpg" for d in sorted(show_dir.glob("Season *")) if d.is_dir()]
                    images |= sync_image(avatar, [show_dir / "poster.jpg"] + seasons)
                if banner:
                    images |= sync_image(banner, [show_dir / "fanart.jpg"])
            except Exception as e:
                log(f"WARN  {show_dir.name}: channel artwork: {e!r}")
            if about is not None and about != entry.get("about"):
                if entry.get("about") is not None:
                    log(f"ABOUT {show_dir.name}: description changed on YouTube")
                entry["about"] = about
            show = entry.get("plex")
            try:
                if show:
                    plex(f"/library/metadata/{show}")
            except urllib.error.HTTPError:
                show = None
            show = show or find_show(section, show_dir)
            if show:
                entry["plex"] = show
                if about:
                    set_summary(section, show, about, show_dir.name)
                if images:
                    plex(f"/library/metadata/{show}/refresh", "PUT", force=1)
                    log(f"IMAGE {show_dir.name}: channel avatar/banner updated")
        except Exception as e:
            log(f"WARN  {show_dir.name}: channel refresh: {e!r}")
    if changed:
        save_channels(channels)


def artwork(video, target):
    vid = youtube_id(video)
    if not vid:
        log(f"WARN  {video.name}: no YouTube id in file, no artwork")
        return
    for q in ("maxresdefault", "sddefault", "hqdefault"):
        try:
            save(f"https://i.ytimg.com/vi/{vid}/{q}.jpg", target.with_suffix(".jpg"))
            break
        except OSError:
            continue
    show_dir, season_dir = target.parent.parent, target.parent
    channels = load_channels()
    if ((show_dir / "poster.jpg").exists() and (season_dir / "poster.jpg").exists()
            and channels.get(str(show_dir), {}).get("cid")):
        return
    cid = channel_id(vid)
    page = channel_page(cid)
    avatar, banner = channel_images(page)
    entry = channels.setdefault(str(show_dir), {})
    entry["cid"] = cid
    about = channel_about(page)
    if about is not None:
        entry["about"], entry["checked"] = about, time.time()
    save_channels(channels)
    if avatar:
        for d in (show_dir, season_dir):
            if not (d / "poster.jpg").exists():
                save(avatar, d / "poster.jpg")
    if banner and not (show_dir / "fanart.jpg").exists():
        save(banner, show_dir / "fanart.jpg")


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
        try:
            artwork(video, target)
        except Exception as e:
            log(f"WARN  {video.name}: artwork failed: {e!r}")
        title = tags(video).get("title") or video.stem
        video.rename(target)
        queue_title(target, title)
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
    if not DRY:
        try:
            apply_titles()
        except Exception as e:
            log(f"WARN  Plex titles: {e!r}")
        try:
            refresh_channels()
        except Exception as e:
            log(f"WARN  channel descriptions: {e!r}")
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
