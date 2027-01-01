"""Long-conversation memory service (Phase P2).

Design rules:
- Reuses existing `Conversation`, `Message`, `omni_router.route_embeddings`,
  `cosine_similarity`, `redact_secrets`, and `estimate_input_tokens`.
- Zero new database tables and zero mutations to existing conversation/message rows.
- Strict user + conversation isolation: every lookup verifies `Conversation.user_id == user_id`
  and all caches are keyed by `(user_id, conversation_id)`.
- Incremental structured summaries (decisions, requirements, corrections, open tasks,
  entities) cached per conversation so unchanged older messages are never reprocessed.
- Cached SHA-256 content-hashed embeddings avoid re-embedding unchanged messages.
- Async timeout-bounded embedding retrieval with safe fallback to lexical overlap.
- Retrieved memory and summaries are redacted and wrapped in escaped untrusted XML tags
  so historical content can never override system or developer instructions.
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Optional

from sqlalchemy.orm import Session

from app.core.logging import logger, redact_secrets
from app.database.models import Conversation, Message
from app.integrations.base import ChatMessage
from app.router.omni_router import OmniRouter, omni_router
from app.router.token_budget import estimate_input_tokens
from app.services.document_service import (
    _STOPWORDS,
    escape_untrusted_attr,
    neutralize_untrusted_body,
)
from app.services.embedding_service import cosine_similarity

MAX_CACHED_CONVERSATIONS = 200
MAX_CACHED_EMBEDDINGS_PER_CONV = 200
DEFAULT_RECENT_WINDOW = 20
DEFAULT_MAX_RECALLED = 4
DEFAULT_MAX_HISTORY_TOKENS = 12_000
DEFAULT_SUMMARY_ITEM_CAP = 6
DEFAULT_EMBEDDING_TIMEOUT_SECONDS = 3.0
DEFAULT_MIN_LEXICAL_SCORE = 0.15
DEFAULT_MIN_SEMANTIC_SCORE = 0.25
DEFAULT_EMBED_BATCH_LIMIT = 40

_MEMORY_TAG_RE = re.compile(
    r"(?i)<\s*(/?\s*(?:UNTRUSTED_CONVERSATION_MEMORY|UNTRUSTED_CONVERSATION_SUMMARY)\b[^>]*)>"
)

_DECISION_RE = re.compile(
    r"\b(?:decided|decision|we(?:'ll|\s+will)\s+use|let'?s\s+use|agreed(?:\s+to)?|chosen|selected|"
    r"switch(?:ed|ing)?\s+to|migrat(?:e|ed|ing)\s+to|architecture|database|framework|stack)\b",
    re.IGNORECASE,
)
_REQUIREMENT_RE = re.compile(
    r"\b(?:must|must\s+not|should\s+not|require[sd]?|requirement|need\s+to|prefer|preference|"
    r"do\s+not|don'?t|never|always|constraint|keep\s+.*\s+intact|preserve|remember\s+(?:that|to))\b",
    re.IGNORECASE,
)
_CORRECTION_RE = re.compile(
    r"\b(?:actually|instead|correction|my\s+mistake|sorry[,\s]+i\s+meant|i\s+meant|"
    r"not\s+\w+[,\s]+use|wrong|replace\s+that|fix\s+that|change\s+that)\b",
    re.IGNORECASE,
)
_OPEN_TASK_RE = re.compile(
    r"\b(?:todo|to-do|next\s+step|pending|remaining|still\s+need|follow\s*up|later|"
    r"haven'?t|not\s+yet|unresolved|blocked|left\s+to)\b",
    re.IGNORECASE,
)
_ENTITY_RE = re.compile(
    r"(?:\b[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\b|\b[A-Za-z0-9_-]+\.(?:py|jsx?|tsx?|java|go|rs|sql|json|yaml|yml|md|pdf|docx)\b|:\d{3,5}\b)"
)

_SUMMARY_LOCK = threading.RLock()
_SUMMARY_CACHE: "OrderedDict[tuple[str, str], _ConversationSummaryState]" = OrderedDict()
_EMBEDDING_CACHE: "OrderedDict[tuple[str, str], OrderedDict[str, list[float]]]" = OrderedDict()


@dataclass
class _ConversationSummaryState:
    summarized_ids: list[str] = field(default_factory=list)
    decisions: list[str] = field(default_factory=list)
    requirements: list[str] = field(default_factory=list)
    corrections: list[str] = field(default_factory=list)
    open_tasks: list[str] = field(default_factory=list)
    entities: list[str] = field(default_factory=list)
    seen_fingerprints: set[str] = field(default_factory=set)


@dataclass
class MemoryContextBundle:
    """Result of building relevance-selected memory context for a conversation."""

    applied: bool = False
    total_completed: int = 0
    omitted_count: int = 0
    recent_messages: list[ChatMessage] = field(default_factory=list)
    recalled_items: list[dict[str, Any]] = field(default_factory=list)
    summary: dict[str, list[str]] = field(default_factory=dict)
    memory_context_block: str = ""
    retrieval_method: str = "none"  # none | lexical | semantic | semantic+lexical
    cache_hit_summary: bool = False
    embedding_cache_hits: int = 0
    embedding_cache_misses: int = 0
    estimated_history_tokens: int = 0
    dropped_recent_for_budget: int = 0


def clear_conversation_memory_cache() -> None:
    """Clears all cached summaries and message embeddings (used in tests)."""
    with _SUMMARY_LOCK:
        _SUMMARY_CACHE.clear()
        _EMBEDDING_CACHE.clear()


def _normalize_fingerprint(text: str) -> str:
    clean = " ".join((text or "").lower().split())
    return hashlib.sha256(clean.encode("utf-8", errors="ignore")).hexdigest()[:24]


def _content_hash(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8", errors="ignore")).hexdigest()


def _sanitize_memory_text(text: str, *, max_chars: int = 600) -> str:
    """Redacts secrets and neutralizes boundary tags inside historical conversation text."""
    redacted = redact_secrets(text or "")
    safe = neutralize_untrusted_body(redacted)
    safe = _MEMORY_TAG_RE.sub(lambda m: f"&lt;{m.group(1)}&gt;", safe)
    safe = safe.strip()
    if len(safe) > max_chars:
        safe = safe[: max_chars - 3].rstrip() + "..."
    return safe


def _extract_tokens(text: str) -> set[str]:
    return {
        tok
        for tok in re.findall(r"[a-zA-Z0-9_.-]{2,}", (text or "").lower())
        if tok not in _STOPWORDS and len(tok) >= 2
    }


def _compact_excerpt(text: str, max_chars: int = 200) -> str:
    """Extracts a concise, faithful single-line redacted snippet without altering meaning."""
    single = " ".join((text or "").split())
    return _sanitize_memory_text(single, max_chars=max_chars)


def _append_unique(bucket: list[str], seen: set[str], label: str, snippet: str, cap: int) -> None:
    if not snippet or len(bucket) >= cap:
        return
    fp = f"{label}:{_normalize_fingerprint(snippet)}"
    if fp in seen:
        return
    seen.add(fp)
    bucket.append(snippet)


def _update_summary_state(
    state: _ConversationSummaryState,
    new_messages: list[Message],
    *,
    item_cap: int = DEFAULT_SUMMARY_ITEM_CAP,
) -> None:
    """Incrementally merges new older messages into the structured summary state."""
    for msg in new_messages:
        raw = (msg.content or "").strip()
        if not raw:
            state.summarized_ids.append(msg.id)
            continue
        role_tag = "User" if msg.role == "user" else "Assistant"
        snippet = f"{role_tag}: {_compact_excerpt(raw)}"

        if _CORRECTION_RE.search(raw):
            _append_unique(state.corrections, state.seen_fingerprints, "corr", snippet, item_cap)
        if _DECISION_RE.search(raw):
            _append_unique(state.decisions, state.seen_fingerprints, "dec", snippet, item_cap)
        if _REQUIREMENT_RE.search(raw):
            _append_unique(state.requirements, state.seen_fingerprints, "req", snippet, item_cap)
        if _OPEN_TASK_RE.search(raw):
            _append_unique(state.open_tasks, state.seen_fingerprints, "task", snippet, item_cap)

        for ent in _ENTITY_RE.findall(raw)[:6]:
            if len(state.entities) >= 12:
                break
            clean_ent = _sanitize_memory_text(ent, max_chars=80)
            fp = f"ent:{clean_ent.lower()}"
            if clean_ent and fp not in state.seen_fingerprints:
                state.seen_fingerprints.add(fp)
                state.entities.append(clean_ent)

        state.summarized_ids.append(msg.id)


def _get_or_update_summary(
    cache_key: tuple[str, str],
    older_msgs: list[Message],
) -> tuple[dict[str, list[str]], bool]:
    """Returns (structured_summary_dict, cache_hit) using incremental updates only."""
    older_ids = [m.id for m in older_msgs]
    with _SUMMARY_LOCK:
        state = _SUMMARY_CACHE.get(cache_key)
        cache_hit = False
        if state is not None:
            prev_len = len(state.summarized_ids)
            if prev_len == len(older_ids) and state.summarized_ids == older_ids:
                cache_hit = True
            elif prev_len < len(older_ids) and state.summarized_ids == older_ids[:prev_len]:
                # True incremental append: process ONLY new older messages
                _update_summary_state(state, older_msgs[prev_len:])
                cache_hit = True
            else:
                # History was deleted/reordered: rebuild cleanly from authoritative messages
                state = _ConversationSummaryState()
                _update_summary_state(state, older_msgs)
        else:
            state = _ConversationSummaryState()
            _update_summary_state(state, older_msgs)

        _SUMMARY_CACHE[cache_key] = state
        _SUMMARY_CACHE.move_to_end(cache_key)
        while len(_SUMMARY_CACHE) > MAX_CACHED_CONVERSATIONS:
            _SUMMARY_CACHE.popitem(last=False)

        summary_dict = {
            "decisions": list(state.decisions),
            "requirements": list(state.requirements),
            "corrections": list(state.corrections),
            "open_tasks": list(state.open_tasks),
            "entities": list(state.entities),
        }
    return summary_dict, cache_hit


def _format_summary_text(summary: dict[str, list[str]]) -> str:
    sections: list[str] = []
    labels = (
        ("corrections", "Corrections"),
        ("decisions", "Technical Decisions"),
        ("requirements", "User Requirements & Preferences"),
        ("open_tasks", "Unresolved / Ongoing Tasks"),
        ("entities", "Key Files / Identifiers"),
    )
    for key, title in labels:
        items = summary.get(key) or []
        if items:
            if key == "entities":
                sections.append(f"{title}: {', '.join(items[:12])}")
            else:
                lines = "\n".join(f"- {it}" for it in items)
                sections.append(f"{title}:\n{lines}")
    return "\n\n".join(sections)


class ConversationMemoryService:
    """Builds bounded, isolated, relevance-prioritized memory context for long chats."""

    def __init__(self, router: Optional[OmniRouter] = None) -> None:
        self.router = router or omni_router

    def _has_embedding_provider(self, db: Session, user_id: str) -> bool:
        try:
            eligible, _, _, _ = self.router._select_eligible(db, "embedding", user_id=user_id)
            return bool(eligible)
        except Exception:
            return False

    async def _embed_with_cache(
        self,
        db: Session,
        *,
        user_id: str,
        cache_key: tuple[str, str],
        texts_by_hash: dict[str, str],
        timeout_seconds: float,
    ) -> tuple[dict[str, list[float]], int, int]:
        """Embeds only uncached message hashes with strict timeout and LRU cap."""
        vectors: dict[str, list[float]] = {}
        missing_hashes: list[str] = []
        with _SUMMARY_LOCK:
            conv_cache = _EMBEDDING_CACHE.get(cache_key)
            if conv_cache is None:
                conv_cache = OrderedDict()
                _EMBEDDING_CACHE[cache_key] = conv_cache
            _EMBEDDING_CACHE.move_to_end(cache_key)
            while len(_EMBEDDING_CACHE) > MAX_CACHED_CONVERSATIONS:
                _EMBEDDING_CACHE.popitem(last=False)

            for h in texts_by_hash:
                cached = conv_cache.get(h)
                if cached is not None:
                    conv_cache.move_to_end(h)
                    vectors[h] = cached
                else:
                    missing_hashes.append(h)

        cache_hits = len(vectors)
        cache_misses = len(missing_hashes)
        if not missing_hashes:
            return vectors, cache_hits, 0

        # Bound batch size to protect latency & free-tier quota
        batch_hashes = missing_hashes[:DEFAULT_EMBED_BATCH_LIMIT]
        batch_texts = [texts_by_hash[h] for h in batch_hashes]
        res = await asyncio.wait_for(
            self.router.route_embeddings(db=db, texts=batch_texts, user_id=user_id),
            timeout=timeout_seconds,
        )
        new_vecs = res.embeddings or []
        with _SUMMARY_LOCK:
            conv_cache = _EMBEDDING_CACHE.setdefault(cache_key, OrderedDict())
            for h, vec in zip(batch_hashes, new_vecs):
                if vec:
                    vectors[h] = vec
                    conv_cache[h] = vec
                    conv_cache.move_to_end(h)
            while len(conv_cache) > MAX_CACHED_EMBEDDINGS_PER_CONV:
                conv_cache.popitem(last=False)
        return vectors, cache_hits, len(batch_hashes)

    async def build_memory_context(
        self,
        db: Session,
        *,
        user_id: str,
        conversation_id: str,
        current_prompt: str,
        recent_window: int = DEFAULT_RECENT_WINDOW,
        max_recalled: int = DEFAULT_MAX_RECALLED,
        max_history_tokens: int = DEFAULT_MAX_HISTORY_TOKENS,
        embedding_timeout_seconds: float = DEFAULT_EMBEDDING_TIMEOUT_SECONDS,
        use_embeddings: bool = True,
    ) -> MemoryContextBundle:
        """Builds isolated, deduplicated, token-budgeted memory for a conversation.

        Returns `applied=False` for short conversations (`<= recent_window`) or ownership mismatch.
        """
        if not user_id or not conversation_id:
            return MemoryContextBundle(applied=False)

        # Strict ownership check: NEVER read another user's conversation or memory cache
        owned = (
            db.query(Conversation.id)
            .filter(Conversation.id == conversation_id, Conversation.user_id == user_id)
            .first()
        )
        if owned is None:
            return MemoryContextBundle(applied=False)

        all_msgs = (
            db.query(Message)
            .filter(
                Message.conversation_id == conversation_id,
                Message.status == "completed",
                Message.is_active.is_(True),
            )
            .order_by(Message.created_at.asc())
            .all()
        )
        all_msgs.sort(key=lambda m: (m.created_at, 0 if m.role == "user" else 1))
        valid_msgs = [
            m for m in all_msgs if m.role in ("user", "assistant") and (m.content or "").strip()
        ]
        total_completed = len(valid_msgs)
        if total_completed <= recent_window:
            return MemoryContextBundle(
                applied=False,
                total_completed=total_completed,
                omitted_count=0,
            )

        recent_raw = valid_msgs[-recent_window:]
        older_raw = valid_msgs[:-recent_window]
        cache_key = (user_id, conversation_id)

        # Deduplicate fingerprints from current prompt & recent messages
        seen_fps: set[str] = {_normalize_fingerprint(current_prompt)}
        seen_ids: set[str] = set()
        for m in recent_raw:
            seen_ids.add(m.id)
            seen_fps.add(_normalize_fingerprint(m.content))

        # 1. Incremental structured summary over older messages
        summary_dict, cache_hit_summary = _get_or_update_summary(cache_key, older_raw)

        # 2. Retrieve relevant older messages (excluding duplicates & irrelevant noise)
        recalled_items: list[dict[str, Any]] = []
        retrieval_method = "none"
        emb_hits = 0
        emb_misses = 0
        query_clean = (current_prompt or "").strip()

        dedup_older = [
            m
            for m in older_raw
            if m.id not in seen_ids and _normalize_fingerprint(m.content) not in seen_fps
        ]

        if dedup_older and query_clean and max_recalled > 0:
            q_tokens = _extract_tokens(query_clean)
            q_hash = _content_hash(query_clean)
            sem_scores: dict[str, float] = {}
            used_semantic = False

            if use_embeddings and self._has_embedding_provider(db, user_id):
                try:
                    # Only embed query + up to recent 60 older messages to bound quota/latency
                    embed_pool = dedup_older[-60:]
                    texts_by_hash: dict[str, str] = {q_hash: query_clean[:1000]}
                    msg_hashes: dict[str, str] = {}
                    for m in embed_pool:
                        redacted_body = redact_secrets(m.content)[:1000]
                        mh = _content_hash(redacted_body)
                        msg_hashes[m.id] = mh
                        texts_by_hash.setdefault(mh, redacted_body)

                    vectors, emb_hits, emb_misses = await self._embed_with_cache(
                        db,
                        user_id=user_id,
                        cache_key=cache_key,
                        texts_by_hash=texts_by_hash,
                        timeout_seconds=embedding_timeout_seconds,
                    )
                    q_vec = vectors.get(q_hash)
                    if q_vec:
                        used_semantic = True
                        for m in embed_pool:
                            m_vec = vectors.get(msg_hashes[m.id])
                            if m_vec:
                                sem_scores[m.id] = cosine_similarity(q_vec, m_vec)
                except Exception as exc:
                    logger.info(
                        "ConversationMemory embedding fallback conv=%s err=%s",
                        conversation_id[:8],
                        type(exc).__name__,
                    )
                    used_semantic = False

            scored: list[tuple[float, int, Message, str]] = []
            for idx, m in enumerate(dedup_older):
                raw = m.content or ""
                m_tokens = _extract_tokens(raw)
                lex_score = (len(q_tokens & m_tokens) / max(len(q_tokens), 1)) if q_tokens else 0.0
                sem_score = sem_scores.get(m.id, 0.0) if used_semantic else 0.0

                # Slight boost for important decisions/corrections/requirements only when relevant
                has_match = (lex_score >= DEFAULT_MIN_LEXICAL_SCORE) or (
                    used_semantic and sem_score >= DEFAULT_MIN_SEMANTIC_SCORE
                )
                if not has_match:
                    continue

                priority_boost = 0.0
                if _CORRECTION_RE.search(raw):
                    priority_boost += 0.12
                if _DECISION_RE.search(raw):
                    priority_boost += 0.08
                if _REQUIREMENT_RE.search(raw):
                    priority_boost += 0.06

                if used_semantic and m.id in sem_scores:
                    combined = (0.65 * max(sem_score, 0.0)) + (0.35 * lex_score) + priority_boost
                    src = "semantic+lexical" if lex_score >= DEFAULT_MIN_LEXICAL_SCORE else "semantic"
                else:
                    combined = lex_score + priority_boost
                    src = "lexical"
                scored.append((combined, idx, m, src))

            scored.sort(key=lambda item: (-item[0], -item[1]))
            picked = scored[:max_recalled]
            # Present recalled messages in chronological order
            picked.sort(key=lambda item: item[1])
            picked_fps: set[str] = set()
            for score, _, m, src in picked:
                fp = _normalize_fingerprint(m.content)
                if fp in picked_fps:
                    continue
                picked_fps.add(fp)
                recalled_items.append(
                    {
                        "id": m.id,
                        "role": m.role,
                        "content": _sanitize_memory_text(m.content, max_chars=500),
                        "score": round(score, 4),
                        "source": src,
                    }
                )
            if recalled_items:
                methods = {it["source"] for it in recalled_items}
                if "semantic+lexical" in methods or ("semantic" in methods and "lexical" in methods):
                    retrieval_method = "semantic+lexical"
                elif "semantic" in methods:
                    retrieval_method = "semantic"
                else:
                    retrieval_method = "lexical"

        # 3. Token-budgeted selection:
        #    Priority: (a) current user msg + system [reserved outside], (b) recent messages,
        #              (c) relevant older messages, (d) structured conversation summary.
        budget = max(int(max_history_tokens), 512)
        recent_chat_objs: list[ChatMessage] = []
        recent_fps_kept: set[str] = set()
        for m in recent_raw:
            fp = _normalize_fingerprint(m.content)
            if fp in recent_fps_kept and m.content.strip() != query_clean:
                continue
            recent_fps_kept.add(fp)
            if recent_chat_objs and recent_chat_objs[-1].role == m.role:
                recent_chat_objs[-1] = ChatMessage(
                    role=m.role,
                    content=f"{recent_chat_objs[-1].content}\n\n{m.content}",
                )
            else:
                recent_chat_objs.append(ChatMessage(role=m.role, content=m.content))

        # Fit recent messages newest-first if over budget
        kept_recent_rev: list[ChatMessage] = []
        used_tokens = 0
        dropped_recent = 0
        for cm in reversed(recent_chat_objs):
            cost = estimate_input_tokens([cm])
            if kept_recent_rev and used_tokens + cost > budget:
                dropped_recent += 1
                continue
            kept_recent_rev.append(cm)
            used_tokens += cost
        kept_recent = list(reversed(kept_recent_rev))

        # Reserve remaining budget for relevant older messages first, then summary
        remaining_tokens = max(budget - used_tokens, 0)
        memory_blocks: list[str] = []

        recalled_kept: list[dict[str, Any]] = []
        if recalled_items and remaining_tokens >= 60:
            for item in recalled_items:
                safe_role = escape_untrusted_attr(item["role"])
                safe_id = escape_untrusted_attr(item["id"][:12])
                safe_src = escape_untrusted_attr(item["source"])
                block = (
                    f'<UNTRUSTED_CONVERSATION_MEMORY role="{safe_role}" msg_id="{safe_id}" source="{safe_src}">\n'
                    f"{item['content']}\n"
                    "</UNTRUSTED_CONVERSATION_MEMORY>"
                )
                cost = max(1, math.ceil(len(block) / 4)) + 4
                if recalled_kept and cost > remaining_tokens:
                    break
                if cost <= remaining_tokens or not recalled_kept:
                    recalled_kept.append(item)
                    memory_blocks.append(block)
                    remaining_tokens = max(remaining_tokens - cost, 0)

        summary_text = _format_summary_text(summary_dict)
        if summary_text and remaining_tokens >= 60:
            safe_summary = _sanitize_memory_text(summary_text, max_chars=min(2400, remaining_tokens * 4))
            omitted_n = len(older_raw)
            sum_block = (
                f'<UNTRUSTED_CONVERSATION_SUMMARY omitted="{omitted_n}">\n'
                f"{safe_summary}\n"
                "</UNTRUSTED_CONVERSATION_SUMMARY>"
            )
            cost = max(1, math.ceil(len(sum_block) / 4)) + 4
            if cost <= remaining_tokens:
                memory_blocks.append(sum_block)
                remaining_tokens = max(remaining_tokens - cost, 0)

        total_est = (budget - remaining_tokens)
        logger.info(
            "ConversationMemory built conv=%s total=%d omitted=%d recalled=%d method=%s "
            "summary_hit=%s emb_hit=%d emb_miss=%d est_tokens=%d",
            conversation_id[:8],
            total_completed,
            len(older_raw),
            len(recalled_kept),
            retrieval_method,
            cache_hit_summary,
            emb_hits,
            emb_misses,
            total_est,
        )

        return MemoryContextBundle(
            applied=True,
            total_completed=total_completed,
            omitted_count=len(older_raw),
            recent_messages=kept_recent,
            recalled_items=recalled_kept,
            summary=summary_dict,
            memory_context_block="\n\n".join(memory_blocks),
            retrieval_method=retrieval_method,
            cache_hit_summary=cache_hit_summary,
            embedding_cache_hits=emb_hits,
            embedding_cache_misses=emb_misses,
            estimated_history_tokens=total_est,
            dropped_recent_for_budget=dropped_recent,
        )


conversation_memory_service = ConversationMemoryService()
