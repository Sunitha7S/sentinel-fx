# Operating guide

The desk watches three currency pairs, lets ten agents argue, and explains its verdict. It
trades **simulated money only** and cannot place a real order. Today it will block every trade,
because no strategy has shown an edge ([ADR 0018](adr/0018-daily-strategies-and-exploratory-evidence.md)).

## Set up (once)

Needs Python 3.12, [uv](https://docs.astral.sh/uv/) and an internet connection. No account, no key.

```powershell
uv sync
uv run sentinel desk open        # creates var/desk, HALTED
uv run sentinel desk refresh     # official prices since 1999
uv run sentinel desk research    # judges the strategies; about 15 seconds
```

`--dir` (before the action) or `SENTINEL_DESK_DIR` puts the desk elsewhere. Avoid a synced
folder.

## Run

```powershell
uv run sentinel desk run         # console at http://127.0.0.1:8321/
```

It looks for a new price every hour. Prices appear on weekdays around 16:00 Frankfurt time.
`sentinel desk cycle` does the same once, for use with Task Scheduler.

| To | Run `uv run sentinel desk ...` |
|---|---|
| See everything | `status` |
| **Stop trading now** | `halt --identity YOU --reason "..."`, or the console's button, or create a file named `HALT` in the desk folder |
| Loosen one step | `resume --identity YOU --reason "..."` (HALTED, then NO_NEW_TRADES, then ACTIVE) |
| Check it is well | `health` (exit code 0 or 1) |
| See what blocked trades would have done | `lessons` |
| Back up | `backup FOLDER` |
| Verify the record | `uv run sentinel audit-verify var/desk/audit.jsonl` |

## What ACTIVE means here

Paper trading is *permitted*, not *likely*. A trade also needs approved evidence, a hold within
the policy's horizon, a quiet calendar and news, and the risk kernel's approval.

## When something is wrong

| You see | Do |
|---|---|
| `the audit chain is broken` | `recover`. It repairs only a last line cut short by a crash. Anything else means tampering or disk damage: restore a backup |
| `published day(s) changed` | The source revised history. Review, then `refresh --accept-revision` and `research` |
| `sources differ` / `official calendar unavailable` | Check the bank's page against `config/known_schedules/official.yaml`. Trading stays blocked meanwhile |
| `schedule only covers up to ...` | Add the coming dates to that file. **It currently ends 2027-04-15**, so calendar checks block from mid-March 2027 |
| `another desk operation is running` | Wait and retry |
| `prices are old` | Check the connection, then `refresh` |

To restore, stop the desk and copy the backup folder's contents into the desk folder.

## Optional local language model

With a local model server on port 11434, set `SENTINEL_LLM_MODEL` to a model name before
`run`. It reads headlines and can only make the desk more cautious.

## Data attribution

Prices: **Source: ECB statistics.** Calendars and headlines: the Federal Reserve, ECB, Bank of
England and Bank of Japan.
