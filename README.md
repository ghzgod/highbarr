<p align="center"><img src="assets/icon.svg" width="96" alt=""></p>

# Highbarr

Highbarr filters Radarr and Sonarr import lists by ratings. It reads each import list you already have, scores every title from
IMDb, TMDb, Rotten Tomatoes and Metacritic (weighted, with a vote-count confidence pull so a title with 40 votes can't outrank one
with 400,000), and hands Radarr or Sonarr only the titles that pass a rating profile you set. The interface follows Radarr's own
layout and wording, so the pages, filters and dialogs should feel familiar.

Highbarr only handles metadata. It never downloads anything and never touches your files unless you ask it to delete a title, the
same way Radarr's own Delete dialog does.

![An import list in Highbarr's poster view, with the score cutoff chart above it](assets/screenshots/list-posters.png)

<sub>Screenshots come from a demo library of made-up films and shows with generated posters. Nothing in them is from a real install.</sub>

## How it works

1. Each import list is **Off**, **Preview** or **Filtering**.
2. **Preview** scores the list and shows what would be accepted or rejected, without changing anything in Radarr or Sonarr.
3. **Filtering** turns off Add Automatically on the original list and adds a `Highbarr: <list name>` Custom List that reads
   Highbarr's filtered feed. Turning filtering off puts the original list back the way it was.
4. Rejected titles stay visible on the Rejected page. Allow one to pass it through anyway, or add it to Radarr's or Sonarr's Import
   List Exclusions.

Check the **List Clean Library** setting in Radarr and Sonarr before you turn filtering on. If it is set to remove movies, titles that
drop off a filtered list can be removed from your library.

## A tour

### Every list in one place

Each import list shows its mode, its rating profile, how many titles pass, and when Radarr or Sonarr last read the filtered feed.
Check one list or all of them on demand, or let Highbarr re-check on a schedule.

![The Lists page with three Radarr lists and one Sonarr list](assets/screenshots/lists.png)

### Rating profiles

A rating profile is the bar a list has to clear: a minimum Highbarr score, a minimum number of IMDb votes, genres to always
reject, and overrides such as "accept anything Rotten Tomatoes rates 60% or higher". One profile can serve many lists, and each
card shows how many titles currently pass.

![Rating profile cards for Default, Top Rated and Series](assets/screenshots/profiles.png)

### See why a title passed or failed

Open any title for the full breakdown: each site's rating, its weight, the vote-confidence adjustment, and every rule in the
profile with a check or a cross. The same dialog shows the title's status in Radarr or Sonarr.

![The title dialog for The Lantern Keeper, showing the score breakdown and the profile rules it passed](assets/screenshots/title.png)

### Table, poster and overview views

Lists open as a table, a poster grid or an overview, like Radarr's own Movies page. Columns, sort order and poster size are
remembered. Drag the score line on the chart to preview a different cutoff before you save it.

![An import list in the table view, light theme](assets/screenshots/list-table-light.png)

### Rejected titles stay in reach

The Rejected page gathers every title any list turned down, with the reason. Allow a title to pass it through anyway, add it to
Import List Exclusions, or delete it from your library if it got in before you started filtering. Titles already on the
exclusions list are marked, so you never exclude the same thing twice.

![The Rejected page with scores, reasons and Allow buttons](assets/screenshots/rejected.png)

### History

Every verdict change is logged: a title that newly passes or fails, one that passes after its ratings change on a re-check, and
everything you allow or exclude by hand.

![The History page with Accepted, Rejected, Allowed and Excluded events](assets/screenshots/history.png)

### Also included

- Sonarr support. Sonarr can't show what a list holds, so Highbarr reads each Sonarr Custom List from its own link.
- Lists Radarr and Sonarr don't offer: RSS and Atom feeds, plain text or CSV, and any JSON feed, mapped with a path to the list.
- Light, dark and automatic themes, keyboard shortcuts, scheduled backups with restore, notifications, and an optional proxy.

## Install

### Unraid

Install **Highbarr** from the Apps tab (Community Applications). Set the Radarr and Sonarr URL and API key in the template, or leave
them blank and add them later under Settings > Connections.

### Docker

```sh
docker run -d --name highbarr \
  -p 7676:7676 \
  -v /path/to/highbarr:/config \
  -e PUID=1000 -e PGID=1000 \
  -e RADARR_URL=http://radarr:7878 -e RADARR_API_KEY=your-radarr-key \
  -e SONARR_URL=http://sonarr:8989 -e SONARR_API_KEY=your-sonarr-key \
  -e HIGHBARR_PUBLIC_URL=http://highbarr:7676 \
  ghcr.io/ghzgod/highbarr:latest
```

Open `http://<host>:7676`. The first visit asks you to set a username and password, as Radarr does.

| Variable | Default | Meaning |
|---|---|---|
| `PUID`, `PGID` | `99`, `100` | User and group that own `/config` and run the app |
| `HIGHBARR_PORT` | `7676` | Port the web UI listens on |
| `RADARR_URL`, `RADARR_API_KEY` | `http://127.0.0.1:7878` | Radarr connection (optional, can be set in the UI) |
| `SONARR_URL`, `SONARR_API_KEY` | `http://127.0.0.1:8989` | Sonarr connection (optional, can be set in the UI) |
| `HIGHBARR_PUBLIC_URL` | `http://127.0.0.1:7676` | The address Radarr and Sonarr use to read Highbarr's feeds. It must be reachable from those containers. |

Anything saved in the UI overrides these variables and is stored in SQLite under `/config`.

## Security

- Authentication is required from the first visit. **Disabled for Local Addresses** is available under Settings > General > Security,
  any request carrying a proxy header (`X-Forwarded-For`, `Forwarded`, `X-Real-IP` or `CF-Connecting-IP`) is never treated as local, so behind a reverse proxy or tunnel everyone signs in.
- Backups under `/config/Backups` contain your Radarr and Sonarr API keys. Treat them like the keys themselves.
- Each feed URL carries a random key so only Radarr and Sonarr can read the filtered lists.

## Development

```sh
uv sync
uv run uvicorn highbarr.main:get_app --factory --port 7676
uv run pytest
uv run ruff check .
```

Bugs and requests: [GitHub issues](https://github.com/ghzgod/highbarr/issues).

## License

GPL-3.0. Interface icons are from [Font Awesome Free](https://fontawesome.com/license/free) (CC BY 4.0). Rating site logos are the
ones Radarr ships and belong to their owners.
