# Discord friend cleanup for macOS

This Python script opens the Discord web client in Google Chrome, clicks through
the **All** Friends list, and reports the newest message in each DM. It uses
browser controls and rendered page elements. It needs Python 3.10 or newer,
Google Chrome, and Discord's English interface.

From this directory, run:

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python prune_friends.py
```

Sign in to Discord in the Chrome window the script opens. The window uses a
dedicated Chrome profile and keeps the login for later runs. While the script is
scanning, let it control that window.

The default run prints **CANDIDATE**, **KEEP**, or **SKIP** for each friend. A
DM qualifies if its latest message is strictly before midnight on the cutoff
date in your Mac's time zone. The default is January 1, 2020. Set a different
cutoff with `--before YYYY-MM-DD`.

Each verified timestamp is saved immediately in `dm-scans.sqlite3` beside
`prune_friends.py`. If the local file is missing, the script copies any
existing database from the Chrome profile directory. If a scan stops, rerun
the command to reuse completed checks and continue. Changing
the cutoff reuses the same timestamps. Use `--refresh` to check every DM again
and update the saved timestamps. Empty and unverified DMs are retried on later
runs. If Discord's UI doesn't expose the account ID, the script keeps results
for that run only.

```sh
python prune_friends.py --before 2021-06-01
python prune_friends.py --before 2021-06-01 --apply
```

Apply mode uses the timestamps already saved for friends in the current
Friends list. It skips friends without a saved timestamp. For each qualifying
friend, it submits **Remove Friend** from the Friends list and immediately
advances to the next candidate. Apply mode skips the post-removal verification and
the separate **Close DM** action. To update the saved timestamps first, run
a separate dry run with `--refresh`. Opening a DM can mark it as read or
bring it into the sidebar, including during a dry run.

Exit status 2 means some friends or DMs were skipped. Exit status 1 means the script
stopped early. If it stops during apply, read the last reported action and
check that friend and DM in Discord before rerunning.
