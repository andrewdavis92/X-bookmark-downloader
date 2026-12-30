# X bookmark downloader

Saves the photos, videos and text of your X (Twitter) bookmarks into one folder per author. It runs as a small Docker container that checks for new bookmarks every few hours.

- Photos are saved at original size and videos at the best quality available.
- When a bookmark quotes another post, that post is saved too, with a link to it.
- Each post is saved once. If any of its files fail, the post is set aside and retried.
- Your bookmarks on X are left alone unless you run `remove_saved`.

## Limits and cost

- X lets apps read only about your **800 most recent bookmarks**. See [Older bookmarks](#older-bookmarks) for a possible way past that.
- X charges for its API from prepaid credit. As listed on [X's pricing page](https://docs.x.com/x-api/getting-started/pricing) in December 2026, reading your own bookmark costs $0.001 when you own the developer app, each photo or video lookup $0.005, a post by someone else $0.005 and a user $0.010. The same item is charged once per UTC day.
- To keep that low, a run asks for bare bookmark IDs first, and stops at the first page with nothing new once everything has been read one time. Set a spending limit in the X developer console if you want a hard stop.

## Set up X

1. Sign in at [console.x.com](https://console.x.com) **with the X account whose bookmarks you want**, and add some credit. The cheap bookmark rate only applies when the same account owns the app.
2. Create an app, and open its user authentication settings.
   - App permissions: **Read**, or **Read and write** if you want to try [removing saved bookmarks](#older-bookmarks)
   - Type of app: **Web App, Automated App or Bot**
   - Callback URI: `http://127.0.0.1:8000/callback`, exactly like that
   - Website URL: any address you like
3. Copy the **OAuth 2.0 Client ID** and **Client Secret**. X shows the secret only once, so save it in 1Password straight away as described next. The bearer token and API keys are not used, because X does not allow them to read bookmarks.

## Set up 1Password

The app reads the X client ID and secret from 1Password when it needs them, and keeps them only in memory.

1. In 1Password, create a vault named `nuc001`. A service account cannot use your Personal, Private or default Shared vault.
2. Add an item named `x-bookmarks` with two fields, `client-id` and `client-secret`, holding the values from X.
3. [Create a service account](https://www.1password.dev/service-accounts/get-started) with **read** access to the `nuc001` vault only. Its token is shown once, so choose **Save in 1Password**, and keep it in a different vault.

If you use other names, change the `op://vault/item/field` references in `.env` to match.

Two secrets still have to be on the server, both in the `state` folder:

- `1password-token` is the service account token. An unattended server needs something to open 1Password with. It can only read that one vault, and you can revoke it from 1Password.
- `token.json` is the X sign-in. X replaces it on every renewal and the old one stops working, so it stays in a local file, where a 1Password outage cannot lose it.

## Run with Docker

The NAS folder must already be mounted on the server.

```bash
git clone https://github.com/andrewdavis92/X-bookmark-downloader.git
cd X-bookmark-downloader
cp .env.example .env
nano .env                                # NAS_PATH, PUID, PGID
mkdir -m 700 state                       # run as the PUID user, on the server's own disk
(umask 077; nano state/1password-token)  # paste the service account token
touch /path/to/nas/folder/.x-bookmarks   # the same folder as NAS_PATH
```

The `.x-bookmarks` file is a safety check. If the NAS is ever not mounted the file is missing, so the run stops instead of filling the server's disk.

Build it, sign in once and try a few bookmarks:

```bash
docker compose build
docker compose run --rm bookmark-downloader login
docker compose run --rm bookmark-downloader verify_setup
docker compose run --rm bookmark-downloader download --limit 5
```

`login` prints an address to open in a browser on any computer. After you approve, the browser lands on a page that does not load. Copy its full address and paste it into the terminal within about 30 seconds.

If the files look right, start it for good:

```bash
docker compose up -d
docker compose logs -f
```

It then runs every `INTERVAL_HOURS` and comes back after a reboot. If the server can start Docker before the NAS is mounted, recreate the container once the NAS is up (`docker compose up -d --force-recreate`), because a container keeps the folder it saw when it started.

To update: `git pull && docker compose up -d --build`.

## Commands

Run these as `docker compose run --rm bookmark-downloader COMMAND`. Only one download can run at a time.

| Command | What it does |
|---|---|
| `login` | Signs in to X. Needed once, or if the sign-in is revoked |
| `verify_setup` | Checks 1Password, the sign-in and both folders |
| `download` | Saves new bookmarks once |
| `download --limit 5` | Stops after 5 new posts |
| `download --dry-run` | Lists new bookmarks without saving them. X still charges for the lookup |
| `download --full` | Reads every page, not only up to the first with nothing new |
| `serve` | Downloads and retries failures on a schedule. This is what the container runs |
| `remove_saved --limit 20` | Removes your oldest listed bookmarks from X, if their files are saved. See below |
| `retry_quarantine` | Retries all failed posts now |
| `show_stats` | Shows totals |
| `clear_cache` | Forgets posts saved over 90 days ago. A later `--full` run would fetch and pay for them again |

## Older bookmarks

X reportedly keeps older bookmarks but lists only the newest 800 or so. Removing listed ones may bring older ones into view. X does not document this and we have not confirmed it, so try a small batch first.

```bash
docker compose stop
docker compose run --rm bookmark-downloader login --allow-removal
docker compose run --rm bookmark-downloader download
docker compose run --rm bookmark-downloader remove_saved --limit 20 --dry-run
docker compose run --rm bookmark-downloader remove_saved --limit 20
docker compose run --rm bookmark-downloader download
```

If the last command saves about 20 posts you had not seen before, it works, and you can repeat the last two with a larger limit. If it saves none, stop there. Start the schedule again with `docker compose up -d`.

- A bookmark is only removed if its text and all its media are in the NAS folder. Posts that failed are kept.
- Removing cannot be undone in place. You can bookmark a post again from the link in its text file, but it then counts as new.
- X charges $0.005 for each removal, plus $0.001 for each bookmark listed while finding them.
- The X app needs **Read and write** permission for this.

## What gets saved

```
@alice/
  1234567890.txt              text, date, link and list of files
  1234567890_1.jpg
  1234567890_2.mp4
  1234567890_quoted_1.link    points to the text file of the quoted post
  _metadata.json
@bob/
  9876543210.txt              the post that alice quoted
  9876543210_1.jpg
```

The `.link` file is a symlink, or a text file holding the path if the NAS does not support symlinks.

The `state` folder holds the database, the logs, the failed posts in `quarantine`, and the two secrets described above. Keep that folder private and on a local disk.

## Without Docker

Needs Python 3.10 or newer on Linux or macOS. Settings can go in `config.yaml` (see `config.example.yaml`).

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e '.[onepassword]'
cp .env.example .env && cp config.example.yaml config.yaml
bookmark-downloader login
bookmark-downloader download
```

On macOS, `bash schedule/install.sh` runs it at 6 AM, 2 PM and 10 PM through launchd, and `bash schedule/uninstall.sh` removes that.

## Development

```bash
pip install -r requirements.txt
pytest
```

`tests/test_end_to_end.py` runs the whole app against `tests/fake_x.py`, a local stand-in for X. [PLAN.md](PLAN.md) is the original design and is kept for history; where the two differ, this file is right.
