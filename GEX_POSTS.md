# GEX posts (SPX / SPY / QQQ)

`gex_post.py` posts dealer-gamma (GEX) levels for SPX, SPY and QQQ to the same Discord webhook as the
channel-info message (`DISCORD_WEBHOOK_URL`), three times per trading day:

| Slot     | Pacific  | Eastern | Meaning               |
|----------|----------|---------|-----------------------|
| `open90` | 8:00 AM  | 11:00   | 90 minutes after open |
| `midday` | 10:30 AM | 1:30 PM | midday                |
| `close`  | 1:30 PM  | 4:30 PM | after the close       |

Each run sends three messages (SPX, SPY, QQQ), each an ANSI code block under 2,000 characters:
a net-GEX ladder around spot, call wall / put wall / king node, cumulative flip, net GEX with and
without the nearest expiry, and the nearest expiry's own nodes. Expiries run from today through
12/31 (set `GEX_HORIZON=YYYY-MM-DD` to change it).

Data is the free Cboe delayed-quote chain (vendor gamma + open interest; open interest is the prior
close). SPX comes from the `_SPX` feed (roots `SPX` and `SPXW`, so the daily 0DTE expiry is included);
strikes are shown without `$` and amounts above $1B show as `B`. Dealer sign is assumed (long calls, short puts). Analysis only, not advice.

Non-trading days are skipped. On early-close days (e.g. 12/24) the `midday` slot is skipped if it
would fire after the close.

## Scheduling (cron-job.org)

Create three jobs, timezone **America/Los_Angeles** (so daylight saving is handled), Mon-Fri:

| Job             | Time (PT) | `slot` input |
|-----------------|-----------|--------------|
| GEX open90      | 08:00     | `open90`     |
| GEX midday      | 10:30     | `midday`     |
| GEX close       | 13:30     | `close`      |

Each job: `POST https://api.github.com/repos/Focuschallenged/discord-0dte-channel-info/actions/workflows/gex-post.yml/dispatches`

Headers:
```
Accept: application/vnd.github+json
Authorization: Bearer <GitHub token with Actions: write on this repo>
X-GitHub-Api-Version: 2022-11-28
Content-Type: application/json
```
Body (change `slot` per job):
```json
{"ref": "main", "inputs": {"slot": "open90"}}
```
Use `"dry_run": "true"` in `inputs` to test without posting. The workflow file must be on `main`
(or dispatch with `ref` set to the branch that has it).

## Local test (no network)

```
python gex_post.py --slot open90 --dry-run --fixture DIR --now 2026-12-03T11:00
```
`DIR` holds `SPY.json` / `QQQ.json` in the Cboe format (`{"data": {"current_price": ..., "options": [...]}}`).
