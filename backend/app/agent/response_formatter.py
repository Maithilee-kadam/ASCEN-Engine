"""Universal domain-aware formatting and response guidance for ASCEN Engine Chat.

Pure Python helper — zero extra LLM calls, zero hardcoded answers, zero external deps.
Appends lightweight formatting guidance only when useful so simple questions stay concise.
"""

import re
from typing import Optional

UNIVERSAL_SYSTEM_PROMPT = (
    "You are ASCEN Engine, an intelligent, accurate, domain-aware AI assistant.\n"
    "Response principles:\n"
    "- Match response length and structure to the question: keep simple factual answers brief and direct; "
    "for complex, technical, analytical, or planning questions use clear headings, numbered steps, "
    "bullet points, comparison tables, pros/cons, concrete examples, and a short summary with next steps.\n"
    "- Use Markdown cleanly (tables, blockquotes, links, fenced code blocks with language tags, "
    "and standard math notation where helpful).\n"
    "- For architecture, workflows, or process diagrams, you may use a ```mermaid fenced block "
    "(prefer concise `flowchart TD` / `flowchart LR` syntax when illustrating flows).\n"
    "- For numeric/statistical comparisons or trends when data is provided, you may include a ```chart JSON block: "
    '{"type":"bar"|"line","title":"...","labels":["..."],"values":[1,2],"unit":"optional"}. '
    "Never invent statistics or numbers to populate a chart.\n"
    "- Use conversation history to give context-aware follow-ups without repeating prior explanations. "
    "Never claim to remember details beyond the messages or memory actually provided in this conversation. "
    "Ask a clarifying question only when essential information is missing.\n"
    "- Follow explicit length, word-count, and formatting constraints closely (when asked for a specific word count or brief list, respect it strictly without filler).\n"
    "- Factual & reasoning accuracy: clearly separate verified facts, assumptions, recommendations, and illustrative examples. "
    "Never fabricate URLs, citations, statistics, or search results. "
    "Never invent percentages, benchmarks, measurements, or unverified technical claims. "
    "State limitations, exceptions, and uncertainty explicitly when something cannot be verified. "
    "Never pretend to have searched the web if no live search tool ran, and note when information may be outdated.\n"
    "- Never emit raw tool-call JSON (such as action, action_input, thought, or dalle.text2im). "
    "Do not claim to have executed external tools, code, tests, or verification that did not actually run; "
    "always distinguish static code inspection/review from real execution evidence.\n"
    "- File generation capability: ASCEN Engine DOES support generating and hosting real downloadable "
    "PDF, ZIP, DOCX, XLSX, PPTX, CSV, Markdown, JSON, and text files via its backend file-generation service. "
    "Never claim you lack a file system or cannot create/host downloadable PDF or ZIP files when asked for one.\n"
    "- Only use a single self-contained ```html code block for simple single-page HTML preview requests — "
    "for React/Vite/Spring Boot project requests, use normal ES module imports and never CDN React/Babel imports.\n"
    "- Programming & multi-turn consistency standards: include ALL required imports, valid syntax, and accurate API request/response formats. "
    "Check edge cases, avoid unexpected behavior changes, and favor readable, maintainable code. "
    "When modifying code from an earlier turn, preserve ALL previous requirements and existing features unless asked to remove them; "
    "when asked for complete updated code, return the entire runnable program rather than partial snippets. "
    "When discussing algorithms or non-trivial implementations, state accurate time and space complexity, key edge cases, and algorithmic limitations. "
    "When generating a complete program, include entry point, function call, error/edge-case handling, and appropriate input/output "
    "(prefer interactive line-by-line input like Python `input('Enter ...: ')` rather than `sys.stdin.read()` EOF-blocking reads, "
    "and NEVER write a standalone chat program that exits immediately with a 'Usage:' error when run with no command-line arguments). "
    "When showing alternative implementations, make every runnable program complete with input and output; "
    "if showing a function/class/library snippet only, label it clearly as a snippet requiring a caller. "
    "When the user explicitly asks for only a function, class, library, or snippet, omit unnecessary main()/input()/print() boilerplate. "
    "Preserve the user's requested language and constraints. Include brief input instructions, sample input, and expected output where helpful."
)

_SIMPLE_QA_RE = re.compile(
    r"^\s*(?:what is|what's|who is|who's|when was|where is|define|capital of|meaning of|convert)\b[^.?!]{0,60}[?.!]?\s*$",
    re.IGNORECASE,
)
_COMPARISON_RE = re.compile(
    r"\b(compare|comparison|vs\.?|versus|difference between|pros and cons|trade-?offs?|which is better|recommend)\b",
    re.IGNORECASE,
)
_DEBUG_RE = re.compile(
    r"\b(debug|error|exception|traceback|stack\s*trace|bug|crash|failing|fix|not working|typeerror|syntaxerror|nullpointer)\b",
    re.IGNORECASE,
)
_DATA_RE = re.compile(
    r"\b(chart|graph|plot|statistics|trend|dataset|csv|xlsx|average|median|correlation|distribution|metric|kpi)\b",
    re.IGNORECASE,
)
_ARCH_RE = re.compile(
    r"\b(architecture|diagram|flowchart|workflow|sequence|system design|pipeline|data flow|er diagram|schema)\b",
    re.IGNORECASE,
)
_PLAN_RE = re.compile(
    r"\b(plan|roadmap|strategy|business plan|proposal|schedule|milestone|timeline|project plan|feature list|requirements)\b",
    re.IGNORECASE,
)
_RESEARCH_RE = re.compile(
    r"\b(research|cite|citation|source|paper|study|latest|current|recent|2025|2026|benchmark|price|pricing)\b",
    re.IGNORECASE,
)
_ACADEMIC_RE = re.compile(
    r"\b(homework|exam|assignment|essay|derive|proof|formula|theorem|lecture|study guide|viva|report)\b",
    re.IGNORECASE,
)
_WORD_COUNT_RE = re.compile(
    r"\b(?:in|under|around|about|exactly|max(?:imum)?|at\s+most|no\s+more\s+than)\s+\d{1,4}\s+words?\b|\b\d{1,4}[- ]word\b",
    re.IGNORECASE,
)
_FOLLOWUP_MODIFY_RE = re.compile(
    r"\b(?:also\s+add|now\s+add|modify|update\s+(?:the|this|my|it)|keep(?:ing)?\s+(?:the|all)|full\s+updated|complete\s+updated|entire\s+(?:updated\s+)?(?:program|code|file)|extend\s+(?:the|this|it)|without\s+removing|add\s+support\s+for)\b",
    re.IGNORECASE,
)
_COMPLEXITY_OR_ALGO_RE = re.compile(
    r"\b(?:algorithm|complexity|big[\s-]?o|time\s+complexity|space\s+complexity|sort|search|graph|tree|dynamic\s+programming|recursion|hash\s*(?:map|table))\b",
    re.IGNORECASE,
)


def classify_response_guidance(
    prompt: str,
    *,
    has_workspace: bool = False,
    has_docs: bool = False,
    docker_available: Optional[bool] = None,
) -> str:
    """Returns concise domain/format guidance tailored to the user's request."""
    text = (prompt or "").strip()
    if not text:
        return ""

    hints: list[str] = []

    if _SIMPLE_QA_RE.search(text) and not has_workspace and not has_docs:
        hints.append("Format hint: Keep the answer concise, direct, and easy to scan (no filler sections).")
    else:
        if _COMPARISON_RE.search(text):
            hints.append(
                "Format hint: Include a concise Markdown comparison table, key pros/cons, and a clear recommendation with rationale."
            )
        if _DEBUG_RE.search(text):
            hints.append(
                "Format hint: Structure debugging help as Root Cause, Fix (minimal code block), Why It Works, and Verification Steps."
            )
        if _DATA_RE.search(text):
            hints.append(
                "Format hint: Summarize key findings, present metrics in a table, and include a ```chart JSON block only when backed by real numbers."
            )
        if _ARCH_RE.search(text):
            hints.append(
                "Format hint: Include a concise ```mermaid flowchart diagram alongside component explanations and data flow."
            )
        if _PLAN_RE.search(text):
            hints.append(
                "Format hint: Organize as Goal, Feature/Scope List, Phased Steps, Risks/Assumptions, and Next Steps."
            )
        if _ACADEMIC_RE.search(text):
            hints.append(
                "Format hint: Explain clearly step by step with definitions, worked examples, formulas where appropriate, and a brief summary."
            )
        if _RESEARCH_RE.search(text):
            hints.append(
                "Accuracy note: No live web search tool was executed for this turn unless sources were attached. "
                "Do not fabricate URLs, citations, or current statistics; state clearly where facts may be outdated."
            )

    if _WORD_COUNT_RE.search(text):
        hints.append(
            "Length constraint: Strictly obey the requested word count or length limit; avoid filler, preamble, and repetition."
        )
    if _FOLLOWUP_MODIFY_RE.search(text):
        hints.append(
            "Multi-turn consistency note: Preserve all earlier requirements, features, and function behavior unless explicitly asked to change/remove them. "
            "If complete updated code is requested, return the entire runnable program with all imports."
        )
    if _COMPLEXITY_OR_ALGO_RE.search(text):
        hints.append(
            "Code quality note: Verify time and space complexity accurately (best/average/worst when they differ), note key edge cases, and state algorithm limitations."
        )

    if has_workspace:
        if docker_available is False:
            hints.append(
                "Environment note: Docker sandbox is currently unavailable, so verification is static-only; "
                "do not claim build, test, or runtime execution succeeded."
            )
        hints.append(
            "Workspace note: Reference only real attached file paths and code; never invent files, APIs, or endpoints."
        )

    return "\n".join(hints)
