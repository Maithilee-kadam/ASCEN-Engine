from typing import Optional
from sqlalchemy.orm import Session
from app.router.omni_router import OmniRouter, omni_router


class RerankService:
    """Improves document search result relevance using hosted reranking APIs."""

    def __init__(self, router: Optional[OmniRouter] = None) -> None:
        self.router = router or omni_router

    async def rerank(
        self,
        db: Session,
        user_id: str,
        query: str,
        documents: list[str],
        top_k: int = 5,
    ) -> list[dict]:
        res = await self.router.route_rerank(
            db=db,
            query=query,
            documents=documents,
            top_n=top_k,
            user_id=user_id,
        )
        return [
            {
                "index": item.index,
                "score": round(item.relevance_score, 4),
                "document": item.document,
            }
            for item in res.results
        ]


rerank_service = RerankService()
