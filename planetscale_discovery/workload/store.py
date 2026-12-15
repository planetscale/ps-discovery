"""Persist workload snapshots as timestamped files."""

import gzip
import io
import json
import os
import re
from pathlib import Path
import time
import uuid
from typing import Any, Dict, Iterator, List, Optional

SNAPSHOT_GLOB = "snapshot-*.json.gz"
BURST_GLOB = "burst-*.json.gz"
# A burst's statements, beside it, when they were spooled rather than inline.
STATEMENTS_GLOB = "burst-*.statements.jsonl.gz"
STATEMENTS_SUFFIX = ".statements.jsonl.gz"
# A spool not yet kept. One that no write touched for this long was left by a
# collect that was killed, because a live spool is written as it reads.
SPOOL_GLOB = ".spool-*.jsonl.gz.tmp"
SPOOL_STALE_SECONDS = 3600
SCHEMA_COPY_GLOB = "schema-*.json.gz"
SCHEMA_FILE = "schema.json"
DISTRIBUTIONS_FILE = "distributions.json"


class WorkloadStore:
    """A directory of snapshots, the schema init read, and a copy of each schema
    the capture saw."""

    def __init__(self, directory: str):
        self.directory = Path(directory)

    @property
    def snapshots_dir(self) -> Path:
        return self.directory / "snapshots"

    @property
    def schema_path(self) -> Path:
        return self.directory / SCHEMA_FILE

    @property
    def bursts_dir(self) -> Path:
        return self.directory / "bursts"

    @property
    def schema_copies_dir(self) -> Path:
        return self.directory / "schemas"

    @property
    def output_dir(self) -> Path:
        return self.directory / "bundle"

    def exists(self) -> bool:
        return self.schema_path.is_file()

    def create(self) -> None:
        """Lay out the directories, owner-only."""
        for path in (self.directory, self.snapshots_dir):
            path.mkdir(parents=True, exist_ok=True)
            os.chmod(path, 0o700)

    def write_schema(self, schema: Dict[str, Any]) -> Path:
        """Store the schema captured at init, for finalize to render from."""
        _atomic_write(
            self.schema_path, json.dumps(schema, indent=2, default=str).encode()
        )
        return self.schema_path

    def read_schema(self) -> Dict[str, Any]:
        with open(self.schema_path, encoding="utf-8") as handle:
            return json.load(handle)

    def schema_copy_path(self, fingerprint: str) -> Path:
        """Where the schema with this fingerprint is kept."""
        # The name goes into a path, so only a real digest is accepted.
        if not re.fullmatch(r"[0-9a-f]{64}", str(fingerprint)):
            raise ValueError(f"not a schema fingerprint: {fingerprint!r}")
        return self.schema_copies_dir / f"schema-{fingerprint}.json.gz"

    def has_schema_copy(self, fingerprint: str) -> bool:
        return self.schema_copy_path(fingerprint).is_file()

    def write_schema_copy(
        self, fingerprint: str, schema: Dict[str, Any], read_by: str, at: Any
    ) -> Path:
        """Keep one copy of each schema the capture sees, named by fingerprint.

        Never modifies an existing file. Two overlapping collects that read
        the same schema write the same name, and the rename makes one of them
        the copy.
        """
        self.schema_copies_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.schema_copies_dir, 0o700)
        path = self.schema_copy_path(fingerprint)
        doc = {"fingerprint": fingerprint, "read_by": read_by, "at": at}
        _atomic_write(
            path,
            gzip.compress(json.dumps({**doc, "schema": schema}, default=str).encode()),
        )
        return path

    def read_schema_copy(self, fingerprint: str) -> Optional[Dict[str, Any]]:
        """The stored copy, or None when this fingerprint has none."""
        path = self.schema_copy_path(fingerprint)
        if not path.is_file():
            return None
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            return json.load(handle)

    def schema_copy_paths(self) -> List[Path]:
        if not self.schema_copies_dir.is_dir():
            return []
        return sorted(self.schema_copies_dir.glob(SCHEMA_COPY_GLOB))

    def schema_copy_bytes(self) -> int:
        return sum(path.stat().st_size for path in self.schema_copy_paths())

    @property
    def distributions_path(self) -> Path:
        return self.directory / DISTRIBUTIONS_FILE

    def write_distributions(self, doc: Dict[str, Any]) -> None:
        """Store the distribution tier's reading, replacing the last one."""
        _atomic_write(
            self.distributions_path, json.dumps(doc, indent=2, default=str).encode()
        )

    def read_distributions(self) -> Optional[Dict[str, Any]]:
        """The stored reading, or None when the tier never ran."""
        if not self.distributions_path.exists():
            return None
        with open(self.distributions_path, encoding="utf-8") as handle:
            return json.load(handle)

    def append_snapshot(self, snapshot: Dict[str, Any]) -> Path:
        """Write one snapshot. Never modifies an existing file."""
        self.snapshots_dir.mkdir(parents=True, exist_ok=True)
        stamp = _stamp(snapshot)
        path = self.snapshots_dir / f"snapshot-{stamp}.json.gz"
        # Suffix rather than overwrite a same-second collect.
        suffix = 1
        while path.exists():
            path = self.snapshots_dir / f"snapshot-{stamp}-{suffix}.json.gz"
            suffix += 1
        _atomic_write(path, gzip.compress(json.dumps(snapshot, default=str).encode()))
        return path

    def snapshot_paths(self) -> List[Path]:
        if not self.snapshots_dir.is_dir():
            return []
        return sorted(self.snapshots_dir.glob(SNAPSHOT_GLOB))

    def read_snapshots(self) -> List[Dict[str, Any]]:
        """Every snapshot, ordered by the server clock recorded inside it."""
        snapshots = []
        for path in self.snapshot_paths():
            try:
                with gzip.open(path, "rt", encoding="utf-8") as handle:
                    snapshots.append(json.load(handle))
            except Exception as e:  # pragma: no cover - corrupt file
                snapshots.append(
                    {"status": "unreadable", "path": str(path), "error": str(e)}
                )
        return sorted(snapshots, key=lambda s: str(s.get("captured_at_server") or ""))

    def spool(self) -> "StatementSpool":
        """A file to write a burst's statements to as they are read, so that no
        window is held in memory. append_burst() keeps it beside the burst."""
        self.bursts_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.bursts_dir, 0o700)
        stale = time.time() - SPOOL_STALE_SECONDS
        for path in self.spool_paths():
            try:
                if path.stat().st_mtime < stale:
                    path.unlink()
            except FileNotFoundError:  # another collect removed it
                pass
        return StatementSpool(self.bursts_dir)

    def spool_paths(self) -> List[Path]:
        """Spools not yet kept: a running collect's, or a killed one's."""
        if not self.bursts_dir.is_dir():
            return []
        return sorted(self.bursts_dir.glob(SPOOL_GLOB))

    def append_burst(
        self, burst: Dict[str, Any], spool: Optional["StatementSpool"] = None
    ) -> Path:
        """Write one burst artifact. Never modifies an existing file.

        With a spool, the statements stay in their own file beside the burst,
        and the burst names it. The burst is written last, so a reader never
        finds a burst whose statements are missing.
        """
        if not burst.get("window_start") or not burst.get("window_end"):
            raise ValueError("a burst must carry window_start and window_end")
        self.bursts_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.bursts_dir, 0o700)
        stamp = _burst_stamp(burst)
        path = self.bursts_dir / f"burst-{stamp}.json.gz"
        suffix = 1
        while path.exists():
            path = self.bursts_dir / f"burst-{stamp}-{suffix}.json.gz"
            suffix += 1
        if spool is not None:
            statements = path.with_name(
                path.name[: -len(".json.gz")] + STATEMENTS_SUFFIX
            )
            spool.keep(statements)
            burst = {
                **burst,
                "statements_file": statements.name,
                "statement_count": spool.count,
            }
        _atomic_write(path, gzip.compress(json.dumps(burst, default=str).encode()))
        return path

    def read_statements(self, burst: Dict[str, Any]) -> Iterator[Dict[str, Any]]:
        """A burst's statements, one at a time, from its file or from the burst
        itself."""
        if "statements_file" not in burst:
            yield from burst.get("statements") or []
            return
        with gzip.open(
            self.bursts_dir / burst["statements_file"], "rt", encoding="utf-8"
        ) as handle:
            for line in handle:
                yield json.loads(line)

    def statement_paths(self) -> List[Path]:
        if not self.bursts_dir.is_dir():
            return []
        return sorted(self.bursts_dir.glob(STATEMENTS_GLOB))

    def burst_paths(self) -> List[Path]:
        if not self.bursts_dir.is_dir():
            return []
        return sorted(self.bursts_dir.glob(BURST_GLOB))

    def read_bursts(self) -> List[Dict[str, Any]]:
        """Every stored burst, ordered by window_start. Does not filter by window."""
        bursts = []
        for path in self.burst_paths():
            try:
                with gzip.open(path, "rt", encoding="utf-8") as handle:
                    burst = json.load(handle)
            except Exception as e:  # pragma: no cover - corrupt file
                burst = {"status": "unreadable", "path": str(path), "error": str(e)}
            burst.setdefault("path", str(path))
            bursts.append(burst)
        return sorted(bursts, key=lambda b: str(b.get("window_start") or ""))

    def log_files_read(self) -> List[str]:
        """Log files an earlier burst already collected."""
        seen = []
        for burst in self.read_bursts():
            for entry in burst.get("files_read") or []:
                name = entry.get("file") if isinstance(entry, dict) else entry
                if name:
                    seen.append(str(name))
        return seen

    def total_bytes(self) -> int:
        return sum(
            path.stat().st_size
            for path in (
                *self.snapshot_paths(),
                *self.burst_paths(),
                *self.statement_paths(),
                *self.spool_paths(),
                *self.schema_copy_paths(),
            )
        )

    def status(self) -> Dict[str, Any]:
        """Session state, with no database connection."""
        snapshots = self.read_snapshots()
        usable = [s for s in snapshots if s.get("status") in ("ok", "degraded")]
        stamps = [
            s["captured_at_server"] for s in usable if s.get("captured_at_server")
        ]
        return {
            "directory": str(self.directory),
            "initialized": self.exists(),
            "snapshots": len(snapshots),
            "usable_snapshots": len(usable),
            "first_snapshot": min(stamps) if stamps else None,
            "last_snapshot": max(stamps) if stamps else None,
            "bursts": len(self.burst_paths()),
            "total_bytes": self.total_bytes(),
            "ready_to_finalize": len(usable) >= 2,
        }


class StatementSpool:
    """Statements written one per line to a gzipped file as they are read.

    The file is hidden until keep() gives it its name, and discard() removes
    it, so an unfinished spool is never read as a burst's statements.
    """

    def __init__(self, directory: Path):
        self.path = directory / f".spool-{uuid.uuid4().hex}.jsonl.gz.tmp"
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        self._raw = os.fdopen(fd, "wb")
        self._text = io.TextIOWrapper(
            gzip.GzipFile(fileobj=self._raw, mode="wb"), encoding="utf-8"
        )
        self.count = 0

    def write(self, statement: Dict[str, Any]) -> None:
        self._text.write(json.dumps(statement, default=str) + "\n")
        self.count += 1

    def _close(self) -> None:
        if self._raw.closed:
            return
        # Closing the text and gzip layers leaves the file open, as gzip does
        # with a file object it was given.
        self._text.close()
        self._raw.flush()
        os.fsync(self._raw.fileno())
        self._raw.close()

    def keep(self, path: Path) -> None:
        self._close()
        os.replace(self.path, path)

    def discard(self) -> None:
        self._close()
        self.path.unlink(missing_ok=True)


def _atomic_write(path: Path, data: bytes) -> None:
    """Write via temp file and rename, owner-only from the moment it exists."""
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    os.replace(tmp, path)


def _stamp(snapshot: Dict[str, Any]) -> str:
    """A YYYYMMDDTHHMMSS stamp from the server clock, else the client's."""
    raw = snapshot.get("captured_at_server") or snapshot.get("captured_at_client")
    digits = re.sub(r"\D", "", str(raw or ""))
    if len(digits) < 14:
        return "unknown"
    return f"{digits[:8]}T{digits[8:14]}"


def _burst_stamp(burst: Dict[str, Any]) -> str:
    """A YYYYMMDDTHHMMSS stamp from the burst's own window_start."""
    digits = re.sub(r"\D", "", str(burst.get("window_start") or ""))
    if len(digits) < 14:
        return "unknown"
    return f"{digits[:8]}T{digits[8:14]}"
