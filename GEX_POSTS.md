# GEX posts (SPX / SPY / QQQ)

`gex_post.py` posts dealer-gamma (GEX) levels for SPX, SPY and QQQ to the same Discord webhook as the
channel-info message (`DISCORD_WEBHOOK_URL`), three times per trading day:

| Slot       | Pacific  | Eastern | Meaning                            | Built from                          |
|------------|----------|---------|------------------------------------|-------------------------------------|
| `open90`   | 8:00 AM  | 11:00   | 90 minutes after open              | **0DTE** chain: SPX, SPY, QQQ       |
| `midday`   | 10:30 AM | 1:30 PM | midday                             | **0DTE** chain: SPX, SPY, QQQ       |
| `spx_late` | 12:30 PM | 3:30 PM | power hour                         | **0DTE** chain: SPX only            |
| `close`    | 1:30 PM  | 4:30 PM | after the close                    | **year-end** map (expiries to 12/31)|

Each run sends three messages (SPX, SPY, QQQ), except `spx_late`, which sends one (SPX). The 0DTE slots use
only the same-day expiry, with every strike within +/-3% of spot and a tight ladder (+/-1.5%) with call wall /
put wall / king node, net above and below spot, and the flip. The `close` slot shows the year-end map: expiries
from tomorrow through 12/31. Each message is an ANSI code block under 2,000 characters:
a net-GEX ladder around spot, call wall / put wall / king node, cumulative flip, net GEX with and
without the nearest expiry, and the nearest expiry's own nodes. Expiries run from today through
12/31 (set `GEX_HORIZON=YYYY-MM-DD` to change it).

Data comes from the **Webull OpenAPI** (vendor gamma, IV and open interest; open interest is the prior
close). If `WEBULL_APP_KEY` is not set the script falls back to the free Cboe delayed-quote feed
(`--source cboe`), which currently returns 403 to GitHub's runners. SPX uses both roots (`SPX` and
`SPXW`, so the daily 0DTE expiry is included) and its spot is derived from put-call parity because
Webull has no index quote; strikes are shown without `$` and amounts above $1B show as `B`.
Dealer sign is assumed (long calls, short puts). Analysis only, not advice.

**How to read the ladder:** each strike's number is net GEX (call gamma minus put gamma) from the prior
close's open interest. It is not live flow: Webull's `open_interest` does not update intraday, so tools that
net against intraday volume or trade side (e.g. positioning heatmaps) can show different signs, notably
on SPY near spot. CALL WALL / PUT WALL are the strikes with the largest call / put gamma above / below
spot, so a wall can sit on a net-negative strike; the tag shows that gross gamma, e.g. `CALL WALL (calls +665)`.
KING is the largest net node by absolute value.

Expiries: the nearest two sessions, every Friday, and each month's last session through 12/31. The
nearest expiry and the year-end expiry use every strike (year-end out to +/-8% of spot, which keeps the
715 QQQ / 775 SPY call nodes in view); the other expiries use coarse strikes (SPX every 25, SPY/QQQ
every 5, within +/-5.5%). One slot is roughly 90 API calls.

## Webull setup (one time)

1. In Webull, create an OpenAPI application and copy its **app key** and **app secret**.
2. In this repo: Settings > Secrets and variables > Actions > add `WEBULL_APP_KEY` and
   `WEBULL_APP_SECRET` (`DISCORD_WEBHOOK_URL` already exists).
3. Run the **GEX Discord Post** workflow once with **`init_token` checked**. Approve the login request in
   the Webull app within 5 minutes. The verified token is stored in the Actions cache and reused by every
   later run (a fresh copy is saved after each run).
4. Run it again with `dry_run` checked for each slot and check the log.
5. If runs start failing with a token error (token expired or the cache was evicted), repeat step 3.

The token is stored in the repo's Actions cache, which anyone with write access to the repo can read.

Non-trading days are skipped. On early-close days (e.g. 12/24) the `midday` slot is skipped if it
would fire after the close.

## Scheduling (cron-job.org)

Create four jobs (the easiest way is to duplicate an existing job and change the title, time and body).
All use timezone **America/Los_Angeles** (so daylight saving is handled), Monday to Friday:

| Job             | Time (PT) | `slot` in the body |
|-----------------|-----------|--------------------|
| GEX open90      | 08:00     | `open90`           |
| GEX midday      | 10:30     | `midday`           |
| GEX spx late    | 12:30     | `spx_late`         |
| GEX close       | 13:30     | `close`            |

Per job, in cron-job.org (Create cronjob):
1. **Title:** as in the table. **URL:**
   `https://api.github.com/repos/Focuschallenged/discord-0dte-channel-info/actions/workflows/gex-post.yml/dispatches`
2. **Execution schedule:** User-defined. Timezone `America/Los_Angeles`; Days of week Mon-Fri; Hours and Minutes
   from the table (e.g. hour 8, minute 0). Leave days of month and months on "every".
3. **Advanced:** Request method **POST**. Headers (the token needs Actions: write on this repo):
   ```
   Accept: application/vnd.github+json
   Authorization: Bearer <GitHub token>
   X-GitHub-Api-Version: 2022-11-28
   Content-Type: application/json
   ```
   Request body (change `slot` per job):
   ```json
   {"ref": "main", "inputs": {"slot": "open90"}}
   ```
4. Save. GitHub answers a successful dispatch with an empty 204; cron-job.org counts any 2xx as success.
5. Use "Test run" once per job; to avoid posting during the test add `"dry_run": "true"` inside `inputs`
   (then remove it and save). Check the Actions tab: each slot takes 2-3 minutes.

The workflow file must be on `main` (or dispatch with `ref` set to the branch that has it).
Early-close days (e.g. 12/24): `midday` and `spx_late` skip themselves if they would fire after the close;
`close` still posts.

## Local test (no network)

```
python gex_post.py --slot open90 --dry-run --fixture DIR --now 2026-12-03T11:00
```
`DIR` holds `SPY.json` / `QQQ.json` in the Cboe format (`{"data": {"current_price": ..., "options": [...]}}`).
