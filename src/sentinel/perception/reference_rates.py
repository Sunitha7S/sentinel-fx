"""ECB euro reference rates: download, seal and verify (source: ECB statistics).

Reuse is free with attribution and the published figures left unchanged; the raw file is
therefore stored byte for byte, addressed by its SHA-256, and re-verified on every load. A
download that changes an already stored day is refused until a human accepts the revision.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import zipfile
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Final

import httpx

from sentinel.domain.rates import RateFix, RateHistory, RateQualityError
from sentinel.domain.types import Currency, to_decimal

__all__ = ["SOURCE", "URL", "RateArchive", "atomic_write", "download", "parse_csv"]

SOURCE: Final = "ecb-euro-reference-rates"
URL: Final = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist.zip"
_MAX_BYTES: Final = 20_000_000
_WANTED: Final = (Currency.USD, Currency.GBP, Currency.JPY)


def download(client: httpx.Client) -> bytes:
    """Fetch the official archive and return the CSV inside it."""
    response = client.get(URL)
    response.raise_for_status()
    if len(response.content) > _MAX_BYTES:
        raise RateQualityError("archive is larger than expected")
    try:
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            info = archive.getinfo("eurofxref-hist.csv")
            if info.file_size > _MAX_BYTES:
                raise RateQualityError("archive member is larger than expected")
            return archive.read(info)
    except (zipfile.BadZipFile, KeyError) as exc:
        raise RateQualityError(f"not the expected archive: {exc}") from exc


def parse_csv(raw: bytes) -> RateHistory:
    """Parse the published CSV. A malformed row is an error, never skipped."""
    fixes = []
    try:
        for row in csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))):
            day = date.fromisoformat(row["Date"].strip())
            rates = {c: to_decimal(row[c.value].strip(), field=f"{day} {c}") for c in _WANTED}
            fixes.append(RateFix(day, rates))
    except RateQualityError:
        raise
    except (KeyError, ValueError, AttributeError, TypeError) as exc:
        raise RateQualityError(f"unreadable reference-rate file: {exc}") from exc
    fixes.sort(key=lambda f: f.day)
    return RateHistory(SOURCE, tuple(fixes))


class RateArchive:
    """Content-addressed raw files plus a manifest naming the current one."""

    def __init__(self, directory: Path) -> None:
        self._dir = directory
        self._manifest = directory / "manifest.json"

    def exists(self) -> bool:
        return self._manifest.exists()

    def load(self) -> RateHistory:
        try:
            manifest = json.loads(self._manifest.read_text(encoding="utf-8"))
            digest = str(manifest["sha256"])
            raw = (self._dir / f"{digest}.csv").read_bytes()
        except (OSError, ValueError, KeyError) as exc:
            raise RateQualityError(f"no usable price history: {exc}") from exc
        if hashlib.sha256(raw).hexdigest() != digest:
            raise RateQualityError("stored price history does not match its hash")
        return parse_csv(raw)

    def save(
        self, raw: bytes, *, fetched_at: datetime, accept_revision: bool = False
    ) -> RateHistory:
        history = parse_csv(raw)
        if self.exists():
            changed = self.load().revisions(history)
            if changed and not accept_revision:
                raise RateQualityError(
                    f"{len(changed)} published day(s) changed, first {changed[0]}; "
                    "review, then accept the revision explicitly"
                )
        digest = hashlib.sha256(raw).hexdigest()
        atomic_write(self._dir / f"{digest}.csv", raw)
        manifest = {
            "sha256": digest,
            "history_sha256": history.sha256,
            "fetched_at": fetched_at.astimezone(UTC).isoformat(),
            "source": SOURCE,
            "url": URL,
            "first": history.days[0].isoformat(),
            "last": history.days[-1].isoformat(),
        }
        atomic_write(self._manifest, json.dumps(manifest, indent=2).encode("utf-8"))
        return history


def atomic_write(path: Path, content: bytes) -> None:
    """Replace ``path`` so that a crash leaves either the old file or the new one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("wb") as fh:
        fh.write(content)
        fh.flush()
        os.fsync(fh.fileno())
    temporary.replace(path)
