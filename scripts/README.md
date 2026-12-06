# Landing the Arctic Shift dumps

`land_arctic_shift.py` downloads the monthly Reddit dumps by torrent and keeps, for each month, only what
the project uses, as Parquet. It runs unattended, one month at a time, newest first.

It lives here and not in the package because the torrent links appear at no fixed date and have to be
pasted by hand, which makes this a manual job. The script itself holds the run; what is specific to these
dumps is in `utils/arctic_shift/`: `torrents.py`, `dumps.py` and `landing.py`, with the queries in `sql/`.

## Running it

From the repository root, once:

```
.venv\Scripts\pip install -r scripts\requirements.txt
```

Then, for every month in the list:

```
.venv\Scripts\python scripts\land_arctic_shift.py
```

And, at any moment, for what is landed so far:

```
.venv\Scripts\python scripts\land_arctic_shift.py --status
```

**Interrupt it whenever you like and run the same command again.** Ctrl+C, a reboot and a power cut are all
the same to it: what is on disk says how far each month got. A torrent resumes after checking its pieces, a
pass over a dump resumes at the first block it has not written, and a finished step is not repeated.

A month whose torrent stalls, or whose dump looks wrong, is skipped and reported at the end, and the run goes
on. The next run tries it again. Only a full disk stops the run. The process runs below normal priority, so the
machine stays usable, and `--workers` and `--memory-gb` take less of it.

Only one run at a time: a second one refuses to start while the first is alive. `--status` is always safe.

Each run also writes its log to `data/pipeline/staging/reddit/logs/`.

## A new month

Paste its link into `arctic_shift_magnets.toml`, from
<https://github.com/ArthurHeitmann/arctic_shift/blob/master/download_links.md>, and run the script. A link to a
bundle of many months also works: only that month's two files are downloaded.

## What comes out

```
data/pipeline/
├── raw/                                the dumps; a month's .zst files go once it has landed
│   └── .torrents/                      the torrents' metadata, so a retry needs no peer to start
└── staging/reddit/
    ├── posts/month=YYYY-MM/            no ads, no user profiles, no NSFW communities;
    │                                   sorted by community and time
    ├── comments/month=YYYY-MM/         same communities, by post and time; the body becomes its length
    ├── communities/month=YYYY-MM/      one row per community seen, NSFW ones included: the activity
    ├── bots/month=YYYY-MM/             authors who behave like robots that month
    ├── manifests/YYYY-MM.json          the source, the filter, the counts, the checksums
    └── exports/r_startups/             that community's history from the file export
```

Read a month, or all of them, directly:

```python
import duckdb

duckdb.sql("""
    SELECT month, count(*) AS posts
    FROM read_parquet('data/pipeline/staging/reddit/posts/month=*/data.parquet', hive_partitioning = true)
    WHERE subreddit = 'startups'
    GROUP BY month ORDER BY month
""")
```

**A month without a manifest is not landed**, whatever else is there: the manifest is the last thing written.

Removed and deleted posts stay, marked. Robots' comments stay too, and the label removes them later: the live
feed counts them, so a model has to see them.

The file exports stay in `raw/`: they are small, and no torrent can bring them back. They overlap with the monthly
dumps from 2024-04 on, so a reader has to pick one source for those months.

## The author key

Authors are stored as a keyed hash, never by name, and they only match across months under the same key. The key
comes from the environment variable `VIRAL_REDDIT_AUTHOR_KEY`, or from `~/.viral_reddit/author_hash.key`, which the
first run creates. **Back that file up.** Every manifest records the key's fingerprint, and a run with a different key
refuses to start. Both names keep the project's first name for that reason: renaming them would lose the key.

## Tests

They need no network and no real dump, and they are not part of the package's CI, because this script's dependencies
are not the package's:

```
.venv\Scripts\python -m pytest scripts\tests
```
