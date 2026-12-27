"""Production document registry: one Cosmos DB (NoSQL) item per document.

Same methods as the local JSON `DocumentRegistry` in models.py, so retriever.py does
not care which one it gets (providers.get_registry decides).

Container layout (created by hand in the Portal, AZURE_STEPS.md section 7):
    id            = doc_id          (e.g. 'tg-42_manual-pdf')
    partition key = /owner          (a user's documents live in one partition)
"""

from dataclasses import asdict
from datetime import datetime
from typing import Any

from src.db.models import DocumentRecord
from src.db.schema import StoredDocument


class CosmosRegistry:
    def __init__(self, container: Any):
        self._container = container

    @staticmethod
    def _to_record(item: dict[str, Any]) -> DocumentRecord:
        # drop Cosmos system fields (_rid, _etag, ...); 'id' is our doc_id
        data = {k: v for k, v in item.items() if not k.startswith("_")}
        data["doc_id"] = data.pop("id")
        return DocumentRecord(**StoredDocument.model_validate(data).model_dump())

    def list_docs(self, owner: str | None = None) -> list[DocumentRecord]:
        if owner is None:
            items = self._container.query_items(
                query="SELECT * FROM c", enable_cross_partition_query=True
            )
        else:
            items = self._container.query_items(
                query="SELECT * FROM c", partition_key=owner
            )
        return sorted((self._to_record(i) for i in items), key=lambda r: r.uploaded_at)

    def get_doc(self, doc_id: str) -> DocumentRecord | None:
        items = list(
            self._container.query_items(
                query="SELECT * FROM c WHERE c.id = @id",
                parameters=[{"name": "@id", "value": doc_id}],
                enable_cross_partition_query=True,
            )
        )
        return self._to_record(items[0]) if items else None

    def upsert(self, record: DocumentRecord) -> None:
        item = {
            k: v.isoformat() if isinstance(v, datetime) else v
            for k, v in asdict(record).items()
        }
        item["id"] = item.pop("doc_id")
        self._container.upsert_item(item)

    def needs_ingest(self, doc_id: str, version: str) -> bool:
        rec = self.get_doc(doc_id)
        return rec is None or rec.version != version or rec.status != "ready"
