# MeTube

Besides manual downloads, MeTube subscriptions feed YouTube series into the TV library. Sonarr cannot download from YouTube, so `metube-sonarr.py` bridges the two.

## How it works

1. A MeTube subscription checks a channel every hour and downloads new videos to `musics/.sonarr-import/<target>/`. Videos that existed before the subscription are marked as seen and not downloaded.
2. Every 15 minutes, cron runs `metube-sonarr.py`, which files finished videos. The last part of the folder decides how:

| `<target>` | Behaviour |
|---|---|
| TheTVDB id of a series present in Sonarr | Imported through Sonarr, with its naming |
| Any other name | Moved to `tv-shows/<name>/Season <year>/<name> - <upload date> - <title>`, without Sonarr |

With a TheTVDB id, a video is imported only when it matches exactly one episode without a file: same title, or failing that same air date (± 1 day) and same length (± 2 min). Otherwise it stays in place and is retried on every run, because TheTVDB often lists an episode after YouTube.

Channels filed by name also get, in Plex, the folder name as show name (unless the name is locked), the YouTube title of each episode, and the channel description, avatar and banner. The script first removes the match that Plex's agent makes with an unrelated show, so never point `<target>` at the folder of a series that Plex matches correctly. Channel details are refreshed once a day.

MeTube subscriptions do not retry failed downloads, so the script does, up to 3 times per video.

## Adding a channel

1. Use a plain name as `<target>`: videos reach Plex at the next run. A TheTVDB id only suits a series whose numbering matters more than speed, because videos then wait, often for days, until TheTVDB lists the episode. In that case, add the series to Sonarr, unmonitored and without a search.
2. In MeTube, subscribe to the channel URL ending in `/videos` (this leaves out Shorts) with the folder `.sonarr-import/<target>`, format MP4, codec H.264, 1080p, and "skip subscriber-only" on. Add a title filter if the channel publishes other things.

## Installation

Runs as a normal user, without root. Needs `python3` and `ffprobe`.

```bash
install -D -m 755 metube-sonarr.py ~/bin/metube-sonarr.py
install -d -m 700 ~/.config/metube-sonarr
install -m 600 /dev/null ~/.config/metube-sonarr/api-key
```

Put the Sonarr API key in `~/.config/metube-sonarr/api-key` and, for the Plex steps, a Plex token in `~/.config/metube-sonarr/plex-token` (mode 600), then add to the user crontab:

```
*/15 * * * * $HOME/bin/metube-sonarr.py >> $HOME/.config/metube-sonarr/log 2>&1
```

`metube-sonarr.py --dry-run` shows what would be done. Container IPs are found by scanning the `lan` network (`172.18.0.0/24`) and cached next to the key.

## Log

| Line | Meaning |
|---|---|
| `DONE` | Video filed |
| `WAIT` | No single matching episode, or series missing from Sonarr; retried on the next run |
| `RETRY` | Failed download sent back to MeTube |
| `SKIP` | The episode or the file already exists |
| `NAME`, `TITLE`, `ABOUT`, `IMAGE` | Show name, episode title, description or artwork set in Plex |
| `MATCH ... removed Plex match` | Wrong Plex match undone |
| `WARN` | A Plex or artwork step failed; the video is still filed |
| `ERROR` | Needs a look |
