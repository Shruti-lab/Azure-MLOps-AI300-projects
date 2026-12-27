import hashlib
import json
import logging
import os
import re
import uuid
from dataclasses import asdict, dataclass

# Requires python version > python 3.11
from datetime import UTC, datetime
from pathlib import Path

from filelock import FileLock
from pydantic import ValidationError

from src.db.schema import DocumentStatus, StoredDocument

logger = logging.getLogger(__name__)

# Production only: the chat-bot user id (e.g. "tg-123456789"). '_' is not allowed
# because it separates the owner from the file name inside a document id.
OWNER_PATTERN = r"^[a-z0-9-]{1,64}$"

# 3c: which status changes are allowed
ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "uploaded": {"processing", "failed"},  # failed: the original could not be stored
    "processing": {"ready", "failed"},
    "ready": {"processing"},  # re-ingest a new version
    "failed": {"processing"},  # retry
}


@dataclass
class DocumentRecord:
    doc_id: str
    file_name: str
    path: str
    version: str
    status: DocumentStatus
    uploaded_at: datetime
    processed_at: datetime | None = None
    error_message: str | None = None
    owner: str | None = None  # production only; None in dev (no users)
    format: str = ""  # production only: "pdf", "md" or "txt"

    def mark(self, new_status: DocumentStatus, error: str | None = None):
        if new_status not in ALLOWED_TRANSITIONS[self.status]:
            raise ValueError(f"Invalid status change: {self.status} to {new_status}")
        self.status = new_status
        if new_status == "ready":
            self.processed_at = datetime.now(UTC)
            self.error_message = None
        elif new_status == "failed":
            self.error_message = error or "Document processing failed"


# ---------- helpers ----------
def create_doc_id(file_name: str, owner: str | None = None) -> str:
    """Collision-free ID derived from the full filename including extension.

    'Azure Function 500.md'  -> 'azure-function-500-md'
    'manual.txt'             -> 'manual-txt'
    'guide.md' vs 'guide.txt' -> different IDs, as required.
    owner 'tg-42', 'a.pdf'   -> 'tg-42_a-pdf': two users never share a document ID.

    The extension separator '.' is replaced by '-', so the result only
    contains characters valid in Azure AI Search key fields ([a-z0-9_-]).
    Without an owner (dev) the ID has no prefix, exactly as before.
    """
    # Use the whole filename (stem + extension), not just the stem.
    normalised = Path(file_name).name.lower()
    slug = re.sub(r"[^a-z0-9]+", "-", normalised).strip("-")
    return slug if owner is None else f"{owner}_{slug}"


def safe_file_name(name: str) -> str:
    """Strip any directory part and unsafe characters from an uploaded file name."""
    base = Path(name.replace("\\", "/")).name
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._")[:100]
    if not cleaned:
        raise ValueError("Invalid file name")
    return cleaned


def compute_version_bytes(data: bytes) -> str:
    """Same content = same version. Edited content = new version."""
    return hashlib.sha256(data).hexdigest()[:12]


def compute_version(file_path: Path) -> str:
    """Same file content = same version. Edited file = new version."""
    return compute_version_bytes(file_path.read_bytes())


def safe_doc_path(docs_dir: str, relative_path: str) -> Path:
    base = Path(docs_dir).resolve()
    candidate = (base / relative_path).resolve()
    if not candidate.is_relative_to(base):  # blocks ../ tricks
        raise ValueError("Invalid document path")
    return candidate


# ---------- registry ----------
class DocumentRegistry:
    """Process-safe JSON registry backed by a FileLock.

    Why FileLock instead of threading.Lock:
    - threading.Lock only guards threads within ONE process (one Python interpreter).
    - Uvicorn runs with --workers N (multiple processes) and Azure Function Apps
      can run multiple concurrent instances, all sharing the same registry.json file.
    - FileLock acquires an OS-level advisory lock, so any process that follows the
      same protocol is blocked until the holder releases it.
    - Writes go to a unique tmp file (uuid4 suffix) so two racing processes can
      never both write to the same .json.tmp path and corrupt each other's output.
    """

    def __init__(self, path: Path):
        self._path = path
        self._lock_path = path.with_suffix(".json.lock")
        self._path.parent.mkdir(parents=True, exist_ok=True)

    def _load_locked(self) -> dict[str, DocumentRecord]:
        """Read the file. Must be called while the FileLock is held."""
        if not self._path.exists():
            return {}
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            items = [StoredDocument.model_validate(x) for x in raw]
        except (json.JSONDecodeError, ValidationError):
            logger.exception("Registry file is invalid")
            raise
        return {i.doc_id: DocumentRecord(**i.model_dump()) for i in items}

    def _save_locked(self, records: dict[str, DocumentRecord]) -> None:
        """Write atomically. Must be called while the FileLock is held.

        Uses a unique tmp filename so two processes that somehow both hold
        the lock (should not happen, but defensive) can't clobber each other.

        In Python, os.replace(src, dst) atomically renames or moves a file or directory from src to dst, silently overwriting dst if it already exists.
        Because the operation is atomic (meaning the operating system executes it as a single, indivisible step), it is the gold standard in Python for safely updating files without risking data corruption.

        Why It Matters (The "Atomic Write" Pattern)

        If you write directly to a live file (like config.json) and your program crashes halfway through, you are left with a half-written, corrupted file. Instead, developers use os.replace() with a temporary file:
        1. Write all new data to a temporary file (config.json.tmp).
        2. Call os.replace("config.json.tmp", "config.json").
        Other processes reading config.json will either see the complete old file or the complete new file—never a broken, half-written state in between.


        os.replace() vs. os.rename()

        Before os.replace() was introduced in Python 3.3, os.rename() behaved inconsistently across operating systems:

        Behavior	os.replace(src, dst)	os.rename(src, dst)
        Linux / macOS	Silently overwrites dst	Silently overwrites dst
        Windows	Silently overwrites dst	Raises FileExistsError if dst exists

        Rule of thumb: Always use os.replace() when you want cross-platform code that overwrites existing files.
        """
        tmp = self._path.with_name(f"registry.{uuid.uuid4().hex}.tmp")
        try:
            data = [asdict(r) for r in records.values()]
            tmp.write_text(
                json.dumps(data, default=lambda o: o.isoformat(), indent=2),
                encoding="utf-8",
            )
            os.replace(tmp, self._path)  # atomic swap
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)

    def list_docs(self, owner: str | None = None) -> list[DocumentRecord]:
        with FileLock(self._lock_path):
            records = self._load_locked()
        rows = [r for r in records.values() if owner is None or r.owner == owner]
        return sorted(rows, key=lambda r: r.uploaded_at)

    def get_doc(self, doc_id: str) -> DocumentRecord | None:
        with FileLock(self._lock_path):
            return self._load_locked().get(doc_id)

    def upsert(self, record: DocumentRecord) -> None:
        with FileLock(self._lock_path):
            records = self._load_locked()
            records[record.doc_id] = record
            self._save_locked(records)

    def needs_ingest(self, doc_id: str, version: str) -> bool:
        with FileLock(self._lock_path):
            rec = self._load_locked().get(doc_id)
        return rec is None or rec.version != version or rec.status != "ready"
