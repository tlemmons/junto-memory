# junto-job: a run ledger for scheduled jobs

Design: `design:job-ledger-v0` (junto). The problem it solves: a job that ran
and found nothing looks the same, in most logs, as a job that never ran.

Every wrapped run appends one JSON row to `~/junto-logs/ledger/YYYY-MM.jsonl`:

```json
{"job":"backup-mongo","host":"sage","run_id":"…","start":"…Z","end":"…Z",
 "duration_s":41.2,"exit":0,"outcome":"ok_found",
 "checked":"/home/…/mongo-backup-….archive.gz","found":291000000,
 "deliverable":"mongo-backup-….archive.gz 291000000B"}
```

`outcome`: `ok_found` · `ok_empty` · `ok` (ran, said nothing about output) ·
`skipped` · `failed` · `killed`. Exit 0 with `"deliverable": false` is `failed`.

The ledger is plain files, not Mongo, so it works while junto is down.

## Use

```bash
./install.sh                                   # -> ~/.local/bin/junto-job + ~/.config/junto-job/
# crontab: put the wrapper in front of the command
15 3 * * * ~/.local/bin/junto-job run backup-mongo -- /path/backup-mongo.sh >> ~/junto-logs/backup-mongo.log 2>&1
7 * * * *  ~/.local/bin/junto-job run job-ledger-check -- ~/.local/bin/junto-job check >> ~/junto-logs/job-ledger-check.log 2>&1
junto-job last                                 # newest row per job
```

A job reports what it checked by printing one line on stdout (the last one wins):

```
LEDGER {"checked":"…","found":3,"deliverable":"file 291MB"}
```

Make `deliverable` a read-back of the output (the file exists and has a size;
the message got a provider id), not "the command returned 0".

## Checker

`junto-job check` reads `jobs.yaml` and reports:

| kind | meaning |
|------|---------|
| overdue | newest row older than `max_gap` (or no rows once the ledger is older than `max_gap`) |
| failed | newest row is `failed` / `killed` |
| no_deliverable | `deliverable: required` but the newest row is a bare `ok` |
| unmanifested | a crontab line or user timer that is neither a manifest job nor in `ignore` |
| checker_error | the checker itself broke (e.g. bad manifest) |

Problems go to Home Assistant (`HA_WEBHOOK`, level=warn, tag `junto-job-ledger`)
when the set of problems changes, again every 12h while unchanged, and once on
recovery. Silent when clean. The checker logs its own row, so a dead checker
shows as an overdue `job-ledger-check`.

## Fail-open

If the wrapper itself breaks, the job still runs (once) and keeps its exit code;
the wrapper's errors go to stderr. Install outside the repo (`install.sh`) so a
branch switch can't remove the file cron calls.
