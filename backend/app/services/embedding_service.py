import math
from typing import Optional
from sqlalchemy.orm import Session
from app.database.models import DocumentChunk, FileRecord
from app.router.omni_router import OmniRouter, omni_router
from app.services.document_service import document_service


def cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


class EmbeddingService:
    """Indexes document chunks using hosted embeddings APIs and runs semantic search."""

    def __init__(self, router: Optional[OmniRouter] = None) -> None:
        self.router = router or omni_router

    async def index_file_chunks(
        self,
        db: Session,
        user_id: str,
        file_record: FileRecord,
        embed_via_api: bool = True,
    ) -> int:
        if not file_record.extracted_text:
            return 0
        texts = document_service.chunk_text(file_record.extracted_text)
        if not texts:
            return 0

        # Call external embeddings API BEFORE mutating existing chunks in SQLite
        vectors: list[list[float] | None] = [None] * len(texts)
        if embed_via_api:
            res = await self.router.route_embeddings(db=db, texts=texts, user_id=user_id)
            vectors = res.embeddings

        # Replace chunks atomically after embeddings succeed
        db.query(DocumentChunk).filter(
            DocumentChunk.file_id == file_record.id,
            DocumentChunk.user_id == user_id,
        ).delete()

        chunks = [
            DocumentChunk(
                user_id=user_id,
                file_id=file_record.id,
                chunk_index=i,
                content=txt,
                embedding=vectors[i] if i < len(vectors) else None,
            )
            for i, txt in enumerate(texts)
        ]
        db.add_all(chunks)
        db.commit()
        return len(chunks)

    async def semantic_search(
        self,
        db: Session,
        user_id: str,
        query: str,
        file_ids: Optional[list[str]] = None,
        top_k: int = 5,
    ) -> list[dict]:
        q = db.query(DocumentChunk).filter(DocumentChunk.user_id == user_id)
        if file_ids:
            q = q.filter(DocumentChunk.file_id.in_(file_ids))
        chunks = q.all()
        if not chunks:
            return []

        embedded_chunks = [c for c in chunks if c.embedding]
        file_ids_seen = {c.file_id for c in chunks if c.file_id}
        file_names: dict[str, str] = {}
        if file_ids_seen:
            for rec in (
                db.query(FileRecord.id, FileRecord.original_name)
                .filter(FileRecord.id.in_(file_ids_seen), FileRecord.user_id == user_id)
                .all()
            ):
                file_names[rec.id] = rec.original_name or "document"

        if embedded_chunks:
            query_res = await self.router.route_embeddings(db=db, texts=[query], user_id=user_id)
            query_vec = query_res.embeddings[0]
            scored = [
                {
                    "chunk_id": c.id,
                    "file_id": c.file_id,
                    "source_name": file_names.get(c.file_id, "document"),
                    "chunk_index": c.chunk_index,
                    "content": c.content,
                    "score": round(cosine_similarity(query_vec, c.embedding), 4),
                    "method": "semantic",
                }
                for c in embedded_chunks
            ]
        else:
            # Explicit non-AI lexical overlap fallback when chunks have no embeddings yet
            q_terms = set(query.lower().split())
            scored = []
            for c in chunks:
                c_terms = set(c.content.lower().split())
                overlap = len(q_terms & c_terms) / max(len(q_terms), 1)
                scored.append(
                    {
                        "chunk_id": c.id,
                        "file_id": c.file_id,
                        "source_name": file_names.get(c.file_id, "document"),
                        "chunk_index": c.chunk_index,
                        "content": c.content,
                        "score": round(overlap, 4),
                        "method": "lexical",
                    }
                )

        scored.sort(key=lambda item: item["score"], reverse=True)
        return scored[:top_k]


embedding_service = EmbeddingService()
