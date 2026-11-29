import hashlib
import json

# from typing import Literal
import logging
import os
import re
import threading
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path


from pydantic import ValidationError

from src.db.schema import DocumentStatus, StoredDocument



logger = logging.getLogger(__name__)

# 3c: which status changes are allowed
ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "uploaded": {"processing"},
    "processing": {"ready", "failed"},
    "ready": {"processing"},    # re-ingest a new version
    "failed": {"processing"},   # retry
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

    def mark(self,new_status: DocumentStatus, error: str|None = None):
        if new_status not in ALLOWED_TRANSITIONS[self.status]:
            raise ValueError(f"Invalid status change: {self.status} to {new_status}")
        self.status = new_status
        if new_status == "ready":
            self.processed_at = datetime.now(UTC)
            self.error_message = None
        elif new_status=="failed":
            self.error_message = error or "Document processing failed"

    

# Few helper functions
def create_doc_id(file_name:str)-> str:
    """'Azure Function 500.md' -> 'azure-function-500' (same file = same id)."""
    core_file_name = Path(file_name).stem.lower()
    return re.sub(r"[^a-z0-9]+", "-", core_file_name).strip("-")

    

def compute_version(file_path: Path) -> str:
    """Same file content = same version. Edited file = new version."""
    return hashlib.sha256(file_path.read_bytes()).hexdigest()[:12]

def safe_doc_path(docs_dir: str, relative_path: str) -> Path:
    base = Path(docs_dir).resolve()
    candidate = (base / relative_path).resolve()
    if not candidate.is_relative_to(base):   # blocks ../ tricks
        raise ValueError("Invalid document path")
    return candidate



# 3d: registry (JSON file notebook)
class DocumentRegistry:
    def __init__(self, path: Path):
        self._path = path
        self._lock = threading.Lock()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._records: dict[str, DocumentRecord] = self._load()

    def _load(self) -> dict[str, DocumentRecord]:
        if not self._path.exists():
            return {}
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            items = [StoredDocument.model_validate(x) for x in raw]
        except (json.JSONDecodeError, ValidationError):
            logger.error("Registry file is invalid", exc_info=True)
            raise
        return {i.doc_id: DocumentRecord(**i.model_dump()) for i in items}

    def _save(self) -> None:
        tmp = self._path.with_suffix(".json.tmp")
        data = [asdict(r) for r in self._records.values()]
        tmp.write_text(
            json.dumps(data, default=lambda o: o.isoformat(), indent=2),
            encoding="utf-8",
        )
        os.replace(tmp, self._path)   # atomic swap

    def list_docs(self) -> list[DocumentRecord]:
        with self._lock:
            return sorted(self._records.values(), key=lambda r: r.uploaded_at)

    def get_doc(self, doc_id: str) -> DocumentRecord | None:
        with self._lock:
            return self._records.get(doc_id)

    def upsert(self, record: DocumentRecord) -> None:
        with self._lock:
            self._records[record.doc_id] = record
            self._save()

    def needs_ingest(self, doc_id: str, version: str) -> bool:
        with self._lock:
            rec = self._records.get(doc_id)
        return rec is None or rec.version != version or rec.status != "ready"