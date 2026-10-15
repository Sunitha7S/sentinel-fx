# ADR 0014 — Single-source series, dataset snapshots and verified-only access (retrospective record)

- **Status:** proposed (retrospective record; this document itself awaits review)
- **Date:** 2026-10-14 (date this record was written; not the date of any original decision)
- **Evidence commits:** `ffdd3d6` and `94e47f2` are cited for history: they introduced
  migrations 0006 and 0007, which are unchanged since, and the commit messages that name
  "ADR 0014". Application code (`src/sentinel/domain/dataset.py`,
  `src/sentinel/store/postgres/dataset_store.py`) changed after `94e47f2` (`22c063b` through
  `f34a1ca`), so every application-code claim here is assessed at `f34a1ca` only. The review
  branch adds only ADR files on top of `f34a1ca`.

## Historical disclaimer

1. **No original ADR 0014 was found** in the inspected Git history, as inspected on
   2026-10-14:
   - no path matching `docs/adr/0014*` exists in the tree of any reachable commit (local
     branches and remote-tracking refs), and there are no stashes;
   - the two unreachable commits in the local object store have no such path in their trees;
   - the one unreachable blob is an older revision of an unrelated design document
     (`02 — Database Schema`), not an ADR 0014.

   When `ffdd3d6` and `94e47f2` first cited "ADR 0014", `docs/adr/` ended at 0013. No remote
   service was contacted, and storage outside the repository was not searched.
2. **This is a retrospective record of verifiable implementation behaviour.** It is not a
   recovered, restored or reconstructed original decision, and it must not be read as one.
3. **The original rationale, the alternatives considered and the original approval status
   are unknown.** This record does not supply them. Where the code states a purpose (for
   example in a docstring), it is quoted as the code's own statement, with its file.
4. **Every claim is limited to behaviour verifiable at the named commits** and in the files
   and tests cited beside it. Tests were read for this record, not run. The database tests
   need PostgreSQL (`tests/db/conftest.py:3-6`) and were not executed while it was written.
   The two forgery routes in §5 were demonstrated by a short in-process check during review;
   no repository test covers them.

Accepting this record would mean accepting it as an accurate description of that behaviour,
not approving, after the fact, decisions whose original reasoning is unknown.

### Evidence labels

- **Verified:** read in source, migrations, manifest or tests at the cited lines. Unlabelled
  statements under "Recorded behaviour" are in this class.
- **History:** established by Git (commit messages, file history, tree contents).
- **Interpretation / inference:** a reading of the evidence by the author of this record;
  marked where it occurs.
- **Unknown:** original rationale, alternatives and approval; not supplied anywhere here.

## Context

**History.** The commit messages name ADR 0014:

- `ffdd3d6`: "M2.1 step 1 (ADR 0014, INV-MD-SINGLE-SOURCE)".
- `94e47f2`: "M2.1 step 2 (ADR 0014): INV-DATA-SNAPSHOT, INV-DATA-SEALED,
  INV-DATA-VERIFIED-ONLY".

**Verified: files that cite "ADR 0014".**

- `migrations/versions/0006_market_series.py:1` names `INV-MD-SINGLE-SOURCE`.
- `migrations/versions/0006_market_series.py:59` is inside an error message.
- `migrations/versions/0007_dataset_snapshots.py:1` names `INV-DATA-SNAPSHOT` and
  `INV-DATA-SEALED`.
- `src/sentinel/domain/dataset.py:1` cites "the VerifiedDataset capability" and names no
  invariant ID.
- `src/sentinel/perception/market_data/ingest.py:7`.
- `src/sentinel/store/postgres/permissions.py:38`.
- `tests/db/test_market_series.py:1` names `INV-MD-SINGLE-SOURCE`.
- `tests/db/test_dataset_snapshots.py:3-5` names `INV-DATA-SNAPSHOT` and `INV-DATA-SEALED`.
- `tests/unit/domain/test_dataset.py:1` names `INV-DATA-SNAPSHOT`.

**Verified: no file cites ADR 0014 for `INV-DATA-VERIFIED-ONLY`.** Neither
`tests/architecture/test_verified_only.py` nor its import-linter contract
(`pyproject.toml:196-204`) mentions ADR 0014. That invariant is linked to ADR 0014 by the
`94e47f2` commit message (history), and, as an inference, by `dataset.py:1` citing ADR 0014
for the `VerifiedDataset` capability that the invariant relies on.

All four invariants are registered in `tests/safety/manifest.py:59-75`.

**Interpretation.** ADR 0001 says that "any change to a safety invariant" is recorded as an
ADR (`docs/adr/0001-record-architecture-decisions.md`, Decision). This record reads the
addition of these invariants as falling under that rule. That is an interpretation, not a
fact the repository establishes. ADR 0015 open question 6 asks, as a fact, that ADR 0014 be
written before ADR 0015 is accepted, or that the citations be removed.

**Verified: purposes stated in the code.** These are the code's own statements, not a
recorded original rationale:

- before migration 0006, "a row from a second provider for an existing bar was silently
  skipped by `ON CONFLICT DO NOTHING` and new bars were mixed into the series"
  (`0006_market_series.py:11-14`);
- the digest is computed "so the same rows give the same hash on every machine, OS, Python
  version and database" (`dataset.py:3-5`);
- "Research code never reads raw candles" (`dataset.py:27`);
- the lock design's intended effect (`0007_dataset_snapshots.py:19-23`).

Quality gating of snapshots (`INV-DATA-QUALITY-GATED`) is recorded in ADR 0015 and is
mentioned here only where snapshot behaviour depends on it.

## Recorded behaviour

### 1. Single-source series registry (`INV-MD-SINGLE-SOURCE`)

Manifest text: "A market-data series has exactly one source: rows from any other source are
refused by the database for every role, and only an owner-controlled trigger registers
series." (`tests/safety/manifest.py:59-62`). "For every role" is subject to the owner and
superuser limit in §5.

Database (migration 0006, unchanged since `ffdd3d6`):

- `sentinel.market_series` has primary key `(symbol, timeframe)` and one non-empty `source`
  (`0006_market_series.py:38-44`). A series is therefore one symbol and one timeframe; the
  source is not part of the key.
- `enforce_series_source()` is `SECURITY DEFINER` with `search_path = sentinel, pg_temp`, and
  EXECUTE is revoked from PUBLIC (`:73-74`, `:100`). It runs `BEFORE INSERT` on each row of
  `market_candles` and `spreads` (`:101-105`).
- The first candle of an unregistered series registers it. A row for an unregistered series
  in any other table is refused with the message "series % % is not registered: % rows need
  its candles first" (`:80-84`). A concurrent first writer is handled by
  `INSERT ... ON CONFLICT DO NOTHING` followed by a strict re-read (`:85-90`).
- A row whose source differs from the registered source is refused (`:92-95`). The trigger
  makes no exception for any role. `test_market_series.py:109` shows the owner refused on
  insert. As §5 records, an owner or superuser can still disable triggers.
- `market_series` refuses UPDATE, DELETE and TRUNCATE through `forbid_mutation()`
  (`:106-113`). The privilege table grants it SELECT only, to `human_admin`, `svc_risk`,
  `svc_learning`, `svc_execution` and `svc_market_data`
  (`src/sentinel/store/postgres/permissions.py:51`, `:63`, `:75`, `:93`, `:100`; migration
  grant at `0006_market_series.py:114`). `svc_audit` has no entry and is therefore denied.

Application (assessed at `f34a1ca`):

- `ingest()` reads the registered source before fetching (`ingest.py:84`). If it differs
  from `provider.name`, a `ProviderError` is raised before the provider is called
  (`:86-90`). The run is then recorded with status FAILED (`:99-100`, `:110`, `:118`). The
  source string written on insert is `provider.name` (`:96`).
- `PostgresDatasetStore.freeze` and `load` compare the snapshot's source with the registered
  source and refuse a mismatch (`dataset_store.py:212-224`, `:340-351`). `judge` makes the
  same comparison for the requested spec's source (`:296-307`); it reads no snapshot. Rows
  streamed for a spec are refused if any row's source differs (`:382-386`).

Tests (`tests/db/test_market_series.py`):

- registration on first insert (`:65`) and independent series (`:78`);
- refusal for new and existing bars (`:87`);
- a refused batch writes nothing, including rollback of a registration in the same batch
  (`:99`);
- owner refusal (`:109`) and spreads (`:128`);
- concurrent first writers (`:148`);
- no service role can write the registry (`:187`), and temp-table shadowing (`:215`);
- SECURITY DEFINER ownership, search_path and EXECUTE (`:241`);
- ingestion fails before fetching (`:267`);
- migration backfill (`:327`) and migration refusal of mixed history (`:340`).

### 2. Dataset snapshots (`INV-DATA-SNAPSHOT`)

Manifest text: "Verified datasets are reproducible and tamper-evident: a snapshot's digest is
a pure, machine-independent function of its rows, and any change to rows or record is refused
on load." (`tests/safety/manifest.py:63-67`). §5 records the limit of "tamper-evident"
against an owner or superuser.

Digest format `sentinel-dataset/v1` (`src/sentinel/domain/dataset.py`, pure domain code,
assessed at `f34a1ca`):

- A spec names symbol (`^[A-Z]{3}_[A-Z]{3}$`), timeframe, source
  (`^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`) and a non-empty UTC range `[start, end)`
  (`:78-79`, `:100-120`).
- Each row is one ASCII line,
  `ts|bid_o|bid_h|bid_l|bid_c|ask_o|ask_h|ask_l|ask_c|tick_volume`, terminated by LF. `ts` is
  UTC with microseconds and a `Z` suffix, and prices use the canonical decimal form
  (`:87-97`, `:165-179`).
- Rows must belong to the spec, lie inside the range and be strictly increasing in time;
  otherwise the digest refuses (`:152-164`). An empty range is refused (`:187-188`).
- `rows_sha256` is the SHA-256 of the row lines. The snapshot `sha256` covers a versioned
  header naming format, symbol, timeframe, source, range, row count and `rows_sha256`
  (`:122-132`, `:183-193`).

Database (migration 0007, unchanged since `94e47f2`):

- `dataset_snapshots` stores format, series, source, range, row count, both hashes and the
  quality provenance (`0007_dataset_snapshots.py:43-61`).
- CHECK constraints allow only a positive row count, format `sentinel-dataset/v1`, verdict
  `PASS`, a non-empty range and 64-hex digests (`:51-64`).
- The exact `(symbol, timeframe, source, range_start, range_end)` combination is unique
  (`:65-66`), and the series must exist in `market_series` (`:67`).
- `check_snapshot()` (`BEFORE INSERT`, SECURITY DEFINER) takes the series' exclusive
  advisory lock. It refuses an unregistered series, a source mismatch, a range ending after
  the newest stored bar, and a `row_count` that differs from the stored candle rows
  (`:76-110`, `:134-137`). It does not recompute hashes. The migration's docstring:
  "The hash itself is recomputed from the rows on every load." (`:15`)
- Snapshots refuse UPDATE, DELETE and TRUNCATE (`:143-151`).
- Only `svc_market_data` may INSERT (`:153`; `permissions.py:101`). `human_admin`,
  `svc_risk`, `svc_learning` and `svc_execution` may SELECT (`:152`; `permissions.py:52`,
  `:64`, `:76`, `:94`).

Application (`src/sentinel/store/postgres/dataset_store.py`, assessed at `f34a1ca`):

- **`freeze`** runs in one transaction under the series' exclusive lock (`:198-281`):
  - it checks registration, source, newest bar and duplicate range;
  - it then judges, digests and attests the rows in one pass;
  - it refuses a range with more rows than the store's `max_rows` (a constructor argument
    defaulting to `DEFAULT_MAX_ROWS`, 1,000,000; `:69`, `:166`, `:251-255`);
  - finally it inserts the record.
- **`load`** is the store's only method that returns snapshot rows (`:314-356`):
  - it runs in a read-only REPEATABLE READ transaction;
  - it refuses an unknown or malformed ID, an unknown format, a non-PASS verdict, a record
    above `max_rows`, a source mismatch, and a configuration the trusted registry does not
    approve;
  - it returns only what `issue_verified_dataset` issues.
- **`list`** returns metadata only (`:358-367`).
- **`issue_verified_dataset`** recomputes row count, `rows_sha256`, `sha256` and the quality
  report, and refuses any mismatch (`dataset.py:481-519`).

Unit tests (`tests/unit/domain/test_dataset.py`):

- golden vector written out by hand (`:92`);
- decimal scale and time zone do not change the digest (`:118`);
- every field participates (`:132`), and purity (`:153`);
- refusal of foreign, out-of-range and unordered rows (`:174`), empty ranges (`:179`) and
  reuse (`:184`);
- spec validation (`:206`) and PASS-only records (`:212`);
- issuance mismatches (`:250`, `:257`).

Database tests (`tests/db/test_dataset_snapshots.py`):

- freeze-then-load reproduces the dataset (`:110`);
- unknown IDs (`:131`) and size limit (`:139`);
- inconsistent requests (`:259`), and empty and duplicate ranges (`:270`);
- the database re-checks snapshots written without the store (`:292`);
- tampering detected on load (`:355`);
- only `svc_market_data` can freeze (`:547`).

### 3. Sealed ranges (`INV-DATA-SEALED`)

Manifest text: "Frozen ranges cannot change: no candle or spread row can be inserted inside a
snapshot's range by any role, and updates, deletes and truncation are refused."
(`tests/safety/manifest.py:68-71`). "By any role" is subject to the owner and superuser limit
in §5.

- `enforce_sealed_ranges()` (`BEFORE INSERT` on each row of `market_candles` and `spreads`,
  SECURITY DEFINER) takes the series' shared advisory lock. It refuses any row whose `ts`
  lies inside a frozen range of that series (`0007_dataset_snapshots.py:113-142`).
  - The owner is refused too (`test_dataset_snapshots.py:395-396`).
  - Re-sending identical existing bars inside a frozen range raises an error rather than
    being skipped (`test_dataset_snapshots.py:397-398`).
- The lock key `(7301, hashtext(symbol || '/' || timeframe))` is shared by the migration and
  `SERIES_LOCK_CLASS` in the store (`0007_dataset_snapshots.py:36`; `dataset_store.py:67-72`).
  The migration's docstring states the intended effect: a freeze waits for ingestion in
  flight, and ingestion that starts during a freeze waits and is then checked against the new
  snapshot (`0007_dataset_snapshots.py:19-23`).
- Updates, deletes and truncation of candles and spreads were already refused by the
  append-only triggers of migration 0005 (`migrations/versions/0005_market_data.py:93-100`).

Tests (`tests/db/test_dataset_snapshots.py`):

- no insert inside a frozen range (`:379`), and spreads too (`:405`);
- overlapping snapshots all seal and all verify (`:424`);
- update, delete and truncate refused (`:437`);
- freeze waits for ingestion in progress and includes its rows (`:461`);
- ingestion waits for a freeze and is then refused (`:499`).

### 4. Verified-only access (`INV-DATA-VERIFIED-ONLY`)

Manifest text: "Research code (backtest, indicators, strategy, learning) cannot reach raw
market data; historical data reaches it only as a VerifiedDataset issued after verification."
(`tests/safety/manifest.py:72-75`)

Three mechanisms, described in `tests/architecture/test_verified_only.py:1-11`. Their limits
are in §5.

1. **Import contract.** An import-linter contract forbids `sentinel.backtest`,
   `sentinel.indicators`, `sentinel.strategy` and `sentinel.learning` from importing
   `sentinel.store`, `sentinel.perception.market_data`, `sentinel.config` and `sentinel.cli`
   (`pyproject.toml:196-204`).
2. **AST checks.**
   - Those packages may not import the modules listed in `RAW_ACCESS`: the internal
     packages above, plus database, migration, HTTP and socket libraries
     (`test_verified_only.py:25-40`, `:96`).
   - Public functions in `backtest` and `learning` may not take a parameter whose annotation
     mentions `Candle` unless it also mentions `VerifiedDataset` (`:74-91`, `:102`).
3. **Issuer key.** `VerifiedDataset.__post_init__` refuses construction unless `_key` is the
   module-private `_ISSUER_KEY` (`dataset.py:448-463`). A source scan permits the names
   `issue_verified_dataset` and `_ISSUER_KEY` only in `domain/dataset.py` and
   `store/postgres/dataset_store.py` (`test_verified_only.py:41-44`, `:107-117`).
   `test_dataset.py:226` checks that direct construction with a wrong key is refused, and
   `test_verified_only.py:120` checks that the scans detect planted violations.

### 5. Limits of these mechanisms (current behaviour)

**Database owner and superuser.**

- ADR 0011 states that these protections "do not defend against a PostgreSQL superuser",
  the owner role, or anyone with access to the database files
  (`docs/adr/0011-database-security-model.md:45-47`). It also says that owners "can disable
  triggers" (`:30`). Every "for every role" or "by any role" claim in this record is subject
  to this limit.
- For audit and policy records, ADR 0011 says load-time hash recomputation detects only
  "edits that do not also rewrite the hashes" (`:49-50`). *Inference:* the snapshot mechanism
  has the same limit.
  - `load` recomputes the digest and the quality report from the stored rows and compares
    them with the stored record (`dataset.py:505-518`).
  - Someone able to bypass the triggers who changes rows inside a frozen range *and*
    consistently rewrites the record's `row_count`, `rows_sha256`, `sha256` and
    `quality_report_sha256` is not detected by this mechanism. The quality engine is pure
    code, so a consistent report hash can be computed outside the system.
  - No external anchoring of snapshot hashes exists in the repository. ADR 0011:51-53
    records external anchoring as future work, for the audit head only.

**In-process forgery of `VerifiedDataset`.** Demonstrated during review; not covered by any
test; not fixed. `VerifiedDataset` is a frozen dataclass whose `_key` is an ordinary init
field (`dataset.py:451-457`). Its only guard is the identity check in `__post_init__`
(`:459-463`). Two routes produce a `VerifiedDataset` whose `candles` were never verified
against its `record`:

1. **`dataclasses.replace`.** `dataclasses.replace(issued, candles=other)` passes every init
   field, including the existing `_key`, to the constructor. The identity check therefore
   passes and the replacement candles are kept.
2. **Subclassing.** `VerifiedDataset` defines no `__init_subclass__` guard. A subclass that
   overrides `__post_init__` can be constructed with any key, and its instances satisfy
   `isinstance(x, VerifiedDataset)`.

Neither route needs `_ISSUER_KEY` or `issue_verified_dataset`, so the source scan in §4 does
not detect them. `test_dataset.py:226` covers only direct construction with a wrong key, and
`:268` only attribute assignment. For comparison, `QualityAttestation` in the same module
is not a dataclass and refuses subclassing and attribute assignment (`dataset.py:342-390`).
Whether to apply the same pattern is an open engineering question, not part of this record.

**Limits of the verified-only AST checks** (`tests/architecture/test_verified_only.py`):

- `_imports` records `from ... import` only when `node.level == 0` (`:58`), so relative
  imports are not checked by this scan. The import-linter contract in §4 is a separate
  layer.
- The scan reads import statements only (`:53-61`). Imports performed at run time (for
  example `importlib.import_module`) are not visible to it.
- The parameter check skips unannotated parameters (`:83-84`). It matches annotation text as
  a substring: an annotation containing `Candle` passes if it also contains
  `VerifiedDataset` (`:85-86`), for example a union of the two.
- The parameter check covers public functions in `backtest` and `learning` only
  (`VERIFIED_ONLY_ENTRY_POINTS`, `:24-25`).

**Research packages are nearly empty at `f34a1ca`.** `backtest` and `indicators` contain
only `__init__.py`, `strategy` contains `detectors`, and `learning` contains `proposals.py`.
*Inference:* the architecture checks therefore constrain little code today.

**Test coverage gaps observed in review.** No change is proposed here.

- The migration-refusal test seeds mixed sources in `market_candles` only
  (`test_market_series.py:312-344`). The spreads-versus-candles branch of the same check
  (`0006_market_series.py:53-57`) is not exercised by it.
- That test asserts the error, not the database's revision or contents after the failed
  upgrade.
- `test_migration_backfills_the_registry_from_existing_history` (`:327`) carries no
  invariant marker.

**Test execution.**

- The database tests skip without `SENTINEL_TEST_DATABASE_URL` and fail when
  `SENTINEL_REQUIRE_DB=1` (`tests/db/conftest.py:3-6`).
- CI's `database` job sets `SENTINEL_REQUIRE_DB: "1"` (`.github/workflows/ci.yml:78`) and
  runs a `postgres:16` service (`:68-77`).
- This record does not establish CI results for `f34a1ca`.

## Operational implications of a series with more than one source

- **During upgrade to revision 0006.**
  - The upgrade refuses, without choosing a source, when stored candles for one
    `(symbol, timeframe)` already have more than one source, or when a spread's source
    differs from its candle's. The error is "stored market history has more than one source
    for a series; resolve it before upgrading (ADR 0014)" (`0006_market_series.py:47-63`;
    candle case tested at `test_market_series.py:340`).
  - **No procedure for "resolving it" is defined anywhere in the repository at `f34a1ca`,
    and it remains undocumented.** This record does not provide one.
  - *Inference:* any future procedure is constrained by candles and spreads being
    append-only from migration 0005 onward (`0005_market_data.py:93-100`). Choosing a
    procedure is a separate decision that needs its own review.
- **After revision 0006.**
  - The database refuses rows from a second source for every role (section 1), subject to
    the owner and superuser limit in §5.
  - *Inference:* the condition can therefore arise only through that limit.
  - If it does, `load` refuses a snapshot whose record source differs from the registered
    source, and the row stream refuses any row whose source differs from the spec
    (`dataset_store.py:340-351`, `:382-386`).
- **Changing a series' source.**
  - `market_series` refuses UPDATE, DELETE and TRUNCATE through triggers (section 1),
    subject to the same §5 limit.
  - The repository defines no mechanism to re-register a series to another source.
  - *Inference:* in a given database, operated as designed, the first source to write a
    `(symbol, timeframe)` is that series' only source.
- **Downgrade functions are not a recovery procedure.**
  - Downgrades exist for 0006 and 0007 (`0006_market_series.py:118-124`;
    `0007_dataset_snapshots.py:157-164`). The 0007 downgrade drops the `dataset_snapshots`
    table and with it every snapshot record (`0007_dataset_snapshots.py:161`).
  - CI runs `alembic upgrade head` followed by `alembic downgrade base` only on the fresh,
    empty database of the `database` job (`.github/workflows/ci.yml:85-90`). No test
    exercises a downgrade on a populated database.
  - The repository does not describe downgrades as an operational procedure, and this record
    does not propose them as one.

## Consequences

- The four invariants above gain a written record of their behaviour, its limits and its
  evidence. Their original rationale stays unknown and is stated as such.
- The existing file citations of "ADR 0014", and the `ffdd3d6` and `94e47f2` commit
  messages, resolve to this record under its current number, with no change to code, tests,
  migrations or the manifest.
- *Inference:* choosing a historical market-data source (ADR 0016, proposed) is affected by
  section 1. The source identifier written first for a series cannot, operated as designed,
  later be changed or mixed in the same database. This record makes no provider decision,
  and no provider is approved.
- Nothing in this record changes `qc_v1`, its status (`PROVISIONAL_UNCALIBRATED`) or any
  threshold, and it creates no approval.

## Open questions

These are not decided by this record. None of the engineering items below has been done.

1. Is a retrospective record under number 0014 acceptable, given that the original intent of
   that number is unknown?
2. What is the procedure for a failed upgrade to 0006 caused by mixed-source history, and
   should the error message keep pointing at this record or at a runbook?
3. Should the two `VerifiedDataset` forgery routes in §5 be closed and covered by tests? If
   so, by what design? This would be a separate, reviewed code change.
4. Should the spreads branch of the mixed-history check, and the database state after a
   refused upgrade, be covered by tests? This would be a separate test change.
5. Should the verified-only AST checks be tightened for the limits listed in §5?
6. Should snapshot hashes be anchored outside the database, so that a consistent rewrite of
   rows and stored hashes becomes detectable?
7. How should the source identity of a series be defined before the first real ingestion,
   given that a series' source cannot be changed later? This belongs with ADR 0016 or its
   own ADR.
8. If an original ADR 0014 draft is later found outside Git, should it be preserved byte for
   byte and reviewed against this record?
