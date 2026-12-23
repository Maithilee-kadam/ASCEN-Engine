import re
from dataclasses import dataclass, field

# All 19 general-purpose coding intent categories supported by ASCEN Engine
CODING_CATEGORIES = (
    "coding_question",
    "code_generation",
    "code_explanation",
    "debugging",
    "code_optimization",
    "dsa",
    "sql",
    "project_generation",
    "frontend_development",
    "backend_development",
    "fullstack_development",
    "api_development",
    "ai_ml",
    "generative_ai",
    "automation",
    "testing",
    "code_review",
    "documentation",
    "deployment",
)

SUPPORTED_LANGUAGES = [
    ("typescript", r"\btypescript\b|\.tsx?\b"),
    ("javascript", r"\bjavascript\b|\bnode\.?js\b|\bes6\b|\.m?jsx?\b"),
    ("python", r"\bpython\b|\bpytest\b|\bpandas\b|\bnumpy\b|\.py\b"),
    ("java", r"\bjava\b|\bspring\s*boot\b|\bmaven\b|\bgradle\b|\.java\b"),
    ("csharp", r"\bc#\b|\bcsharp\b|\.net\b|\basp\.net\b|\.cs\b"),
    ("cpp", r"\bc\+\+\b|\bcpp\b|\.cpp\b|\.hpp\b"),
    ("c", r"(?<!\+)\b(?:in|using|write|build|program)\s+c\b|\.c\b"),
    ("go", r"\bgolang\b|\bgo\s+(?:api|server|program|service|code)\b|\.go\b"),
    ("rust", r"\brust\b|\bcargo\b|\.rs\b"),
    ("php", r"\bphp\b|\blaravel\b|\.php\b"),
    ("ruby", r"\bruby\b|\brails\b|\.rb\b"),
    ("kotlin", r"\bkotlin\b|\.kt\b"),
    ("swift", r"\bswift\b|\bswiftui\b|\.swift\b"),
    ("sql", r"\bsql\b|\bmysql\b|\bpostgres(?:ql)?\b|\bsqlite\b|\.sql\b"),
    ("html", r"\bhtml5?\b|\.html\b"),
    ("css", r"\bcss3?\b|\btailwind\b|\bbootstrap\b|\.css\b"),
]

SUPPORTED_FRONTENDS = [
    ("nextjs", r"\bnext\.?js\b"),
    ("react-vite", r"\breact\b|\bvite\b"),
    ("vue", r"\bvue(?:\.?js)?\b"),
    ("angular", r"\bangular\b"),
    ("html-css-js", r"\bvanilla\s+js\b|\bhtml\s*(?:and|&|\+)\s*css\b"),
]

SUPPORTED_BACKENDS = [
    ("spring-boot", r"\bspring\s*boot\b"),
    ("fastapi", r"\bfastapi\b"),
    ("django", r"\bdjango\b"),
    ("flask", r"\bflask\b"),
    ("express", r"\bexpress(?:\.?js)?\b|\bnode\.?js\b"),
    ("aspnet-core", r"\basp\.net(?:\s*core)?\b"),
    ("laravel", r"\blaravel\b"),
    ("go-http", r"\bgolang\b|\bgin\b|\bfiber\b"),
]

SUPPORTED_DATABASES = [
    ("mysql", r"\bmysql\b"),
    ("postgresql", r"\bpostgres(?:ql)?\b"),
    ("mongodb", r"\bmongo(?:db)?\b"),
    ("sqlite", r"\bsqlite\b"),
    ("redis", r"\bredis\b"),
    ("h2", r"\bh2\b"),
]

SUPPORTED_AI_ML = [
    ("rag", r"\brag\b|\bretrieval[\s-]?augmented\b|\bpdf\s+q\s*&?\s*a\b|\bquestion[\s-]?answering\b"),
    ("langchain", r"\blangchain\b"),
    ("pytorch", r"\bpytorch\b|\btorch\b"),
    ("tensorflow", r"\btensorflow\b|\bkeras\b"),
    ("scikit-learn", r"\bscikit[\s-]?learn\b|\bsklearn\b|\bhouse[\s-]?price\b|\bregression\b|\bclassification\b|\bprediction\b"),
    ("pandas", r"\bpandas\b"),
    ("numpy", r"\bnumpy\b"),
    ("llm", r"\bllm\b|\bchatbot\b|\bgenerative\s+ai\b|\bopenai\b|\bgemini\b"),
]

_REVIEW_RE = re.compile(r"\b(code\s+review|review\s+(?:this|my|the|an\s+existing).{0,35}\b(?:code|project|pr|file|implementation|function|class|api)|audit\s+(?:this|my)\s+code)\b", re.IGNORECASE)
_CS_CONCEPTS_RE = re.compile(r"\b(dependency\s+injection|polymorphism|inheritance|encapsulation|abstraction|oop|solid\s+principles|design\s+patterns?|mvc|microservices?|rest(?:ful)?\s+api|graphql|jwt|oauth|acid|indexing|deadlock|concurrency|multithreading|big[\s-]?o|hash\s+table|recursion|closures?|promises?|middleware|orm|docker|kubernetes)\b", re.IGNORECASE)
_DEBUG_RE = re.compile(r"\b(debug|fix\s+(?:this|the|my|an?)|traceback|stack\s*trace|syntax\s*error|type\s*error|reference\s*error|null\s*pointer|exception|not\s+working|failing|crash(?:ing)?|bug\s+in|error\s+(?:in|with|when))\b", re.IGNORECASE)
_OPTIMIZE_RE = re.compile(r"\b(optimi[sz]e|improve\s+performance|make\s+(?:this|it)\s+faster|reduce\s+time\s+complexity|refactor\s+(?:for|to\s+improve)|clean\s+up\s+this\s+code)\b", re.IGNORECASE)
_EXPLAIN_RE = re.compile(r"^\s*(?:explain|walk\s+me\s+through|what\s+does\s+this|how\s+does\s+this|break\s+down\s+this\s+code|describe\s+how)\b|\bexplain\s+(?:inheritance|polymorphism|recursion|closures?|async|await|promises?|oop|generics|decorators|hooks|middleware|sql\s+joins?)\b", re.IGNORECASE)
_TEST_RE = re.compile(r"\b(unit\s+tests?|integration\s+tests?|write\s+tests?|generate\s+tests?|pytest|junit|jest|vitest|test\s+suite|mock\s+tests?)\b", re.IGNORECASE)
_DEPLOY_RE = re.compile(r"\b(dockerfile|docker[\s-]?compose|kubernetes|k8s|ci/cd|github\s+actions|deployment\s+config|nginx\s+config|terraform|helm\s+chart|deploy\s+to)\b", re.IGNORECASE)
_DOC_RE = re.compile(r"\b(generate\s+(?:a\s+)?(?:complete\s+)?readme|write\s+(?:a\s+)?(?:complete\s+)?readme|api\s+documentation|technical\s+documentation|openapi\s+spec|swagger\s+doc)\b", re.IGNORECASE)
_DSA_RE = re.compile(r"\b(two\s+sum|three\s+sum|binary\s+search|linked\s+list|binary\s+tree|graph\s+traversal|bfs|dfs|dijkstra|dynamic\s+programming|dp\s+solution|sliding\s+window|two\s+pointers|heap|priority\s+queue|trie|lru\s+cache|merge\s+sort|quick\s+sort|leetcode|dsa|big[\s-]?o|time\s+complexity|space\s+complexity)\b", re.IGNORECASE)
_SQL_RE = re.compile(r"\b(sql\s+query|select\s+.+\s+from|find\s+duplicate|duplicate\s+(?:database\s+)?records?|group\s+by|inner\s+join|left\s+join|window\s+function|cte|subquery|normalize\s+table|index\s+optimization|mysql\s+query|postgres\s+query)\b", re.IGNORECASE)
_AUTOMATION_RE = re.compile(r"\b(file\s+organizer|automation\s+script|automate|web\s+scraper|batch\s+rename|cron\s+job|folder\s+watcher|csv\s+processor|email\s+sender\s+script|backup\s+script)\b", re.IGNORECASE)
_GENAI_RE = re.compile(r"\b(rag\s+(?:app|application|system|pipeline)|pdf\s+q\s*&?\s*a|pdf\s+question[\s-]?answering|llm\s+(?:app|agent|chatbot)|ai\s+resume\s+analyzer|ai\s+chatbot|generative\s+ai|langchain|vector\s+database|embeddings?\s+search)\b", re.IGNORECASE)
_AIML_RE = re.compile(r"\b(house[\s-]?price\s+prediction|machine\s+learning|ml\s+(?:model|project|pipeline)|scikit[\s-]?learn|sklearn|pytorch|tensorflow|deep\s+learning|neural\s+network|sentiment\s+analysis|classification\s+model|regression\s+model|data\s+analysis\s+(?:tool|project))\b", re.IGNORECASE)
_FULL_PROJECT_VERB_RE = re.compile(r"\b(create|build|develop|generate|make|scaffold|implement|design\s+and\s+build)\b", re.IGNORECASE)
_FULL_PROJECT_NOUN_RE = re.compile(
    r"\b(management\s+system|full[\s-]?stack|e[\s-]?commerce|hospital\s+(?:app|application|system)|"
    r"task\s+management|resume\s+analyzer|question[\s-]?answering\s+(?:app|application|system)|"
    r"prediction\s+(?:project|app|application|system)|dashboard|rest\s+api|crud\s+(?:app|application|system|api)|"
    r"web\s+app(?:lication)?|complete\s+project|multi[\s-]?file\s+project|starter\s+project|"
    r"backend\s+and\s+frontend|frontend\s+and\s+backend|chatbot\s+(?:app|application|project)|"
    r"spring\s*boot|fastapi\s+(?:rest\s+)?api|django\s+(?:app|project)|flask\s+(?:app|project)|"
    r"express\s+(?:rest\s+)?api|rag\s+application|file\s+organizer\s+(?:automation\s+)?project|automation\s+project|library\s+system|"
    r"inventory\s+system|booking\s+system|blog\s+(?:app|platform)|chat\s+(?:app|application))\b",
    re.IGNORECASE,
)
_QUESTION_PREFIX_RE = re.compile(r"^\s*(?:what\s+is|difference\s+between|when\s+should|how\s+do\s+i|why\s+is|which\s+is\s+better|can\s+you\s+explain)\b", re.IGNORECASE)


@dataclass
class CodingIntent:
    category: str  # One of CODING_CATEGORIES or "none"
    is_project_generation: bool = False
    languages: list[str] = field(default_factory=list)
    frontend: list[str] = field(default_factory=list)
    backend: list[str] = field(default_factory=list)
    databases: list[str] = field(default_factory=list)
    ai_ml: list[str] = field(default_factory=list)
    prompt_hint: str = ""


def _match_list(text: str, table: list[tuple[str, str]]) -> list[str]:
    return [name for name, pat in table if re.search(pat, text, re.IGNORECASE)]


def classify_coding_request(prompt: str, *, has_documents: bool = False) -> CodingIntent:
    """Dynamically classifies any programming request into one of 19 categories
    and detects languages, frameworks, databases, and AI/ML libraries.
    """
    text = (prompt or "").strip()
    if not text:
        return CodingIntent(category="none")

    languages = _match_list(text, SUPPORTED_LANGUAGES)
    frontend = _match_list(text, SUPPORTED_FRONTENDS)
    backend = _match_list(text, SUPPORTED_BACKENDS)
    databases = _match_list(text, SUPPORTED_DATABASES)
    ai_ml = _match_list(text, SUPPORTED_AI_ML)

    has_build_verb = bool(_FULL_PROJECT_VERB_RE.search(text))
    has_proj_noun = bool(_FULL_PROJECT_NOUN_RE.search(text))
    has_multi_stack = bool(frontend and (backend or databases or ai_ml)) or bool(backend and databases)
    is_question = bool(_QUESTION_PREFIX_RE.search(text)) and "```" not in text

    # Priority-ordered intent detection (single responsibility per workflow)
    if _REVIEW_RE.search(text) or (has_documents and re.search(r"\breview\b", text, re.IGNORECASE)):
        return CodingIntent(
            category="code_review",
            languages=languages,
            frontend=frontend,
            backend=backend,
            databases=databases,
            ai_ml=ai_ml,
            prompt_hint="Perform a structured code review: correctness, security, edge cases, performance, maintainability, and concrete suggested fixes.",
        )

    if _DEBUG_RE.search(text):
        return CodingIntent(
            category="debugging",
            languages=languages,
            frontend=frontend,
            backend=backend,
            databases=databases,
            ai_ml=ai_ml,
            prompt_hint="Identify the root cause of the error, provide the complete corrected code in a fenced block with language tag, explain why the fix works, and suggest a test to verify it.",
        )

    if _OPTIMIZE_RE.search(text):
        return CodingIntent(
            category="code_optimization",
            languages=languages,
            frontend=frontend,
            backend=backend,
            databases=databases,
            ai_ml=ai_ml,
            prompt_hint="Provide the optimized version with time/space complexity comparison (before vs after) and explain each improvement.",
        )

    if _DOC_RE.search(text):
        return CodingIntent(
            category="documentation",
            languages=languages,
            frontend=frontend,
            backend=backend,
            databases=databases,
            ai_ml=ai_ml,
            prompt_hint="Generate clear, complete technical documentation with overview, prerequisites, installation, run commands, configuration, API endpoints, and usage examples.",
        )

    if _TEST_RE.search(text) and not (has_build_verb and has_multi_stack):
        return CodingIntent(
            category="testing",
            languages=languages,
            frontend=frontend,
            backend=backend,
            databases=databases,
            ai_ml=ai_ml,
            prompt_hint="Generate thorough, runnable unit/integration tests covering happy paths, edge cases, and error handling with clear assertions.",
        )

    if _DEPLOY_RE.search(text) and not (has_build_verb and has_multi_stack):
        return CodingIntent(
            category="deployment",
            languages=languages,
            frontend=frontend,
            backend=backend,
            databases=databases,
            ai_ml=ai_ml,
            prompt_hint="Provide secure, production-ready deployment configuration files (no hardcoded secrets, non-root containers, healthchecks, and clear run steps).",
        )

    if _DSA_RE.search(text):
        return CodingIntent(
            category="dsa",
            languages=languages,
            ai_ml=ai_ml,
            prompt_hint="Provide the optimal algorithm solution with clean code, concise intuition, example input/output walkthrough, and time & space complexity.",
        )

    if _SQL_RE.search(text) and not (has_build_verb and (frontend or backend)):
        return CodingIntent(
            category="sql",
            languages=list(set(languages + ["sql"])),
            databases=databases,
            prompt_hint="Provide clean, standard SQL with explanation, sample schema/output, and indexing or performance notes.",
        )

    if _EXPLAIN_RE.search(text) and not (has_build_verb and has_proj_noun):
        return CodingIntent(
            category="code_explanation",
            languages=languages,
            frontend=frontend,
            backend=backend,
            databases=databases,
            ai_ml=ai_ml,
            prompt_hint="Explain clearly step-by-step with a concise, runnable code example and expected output.",
        )

    # Full multi-file project generation (dynamic across ANY language/stack/domain!)
    if has_build_verb and (has_proj_noun or has_multi_stack) and not is_question:
        if _GENAI_RE.search(text):
            cat = "generative_ai"
        elif _AIML_RE.search(text):
            cat = "ai_ml"
        elif frontend and (backend or databases):
            cat = "fullstack_development"
        elif backend and not frontend:
            cat = "api_development" if "api" in text.lower() else "backend_development"
        elif frontend and not backend:
            cat = "frontend_development"
        elif _AUTOMATION_RE.search(text):
            cat = "automation"
        else:
            cat = "project_generation"
        # Note: single simple automation scripts ("Create a Python file organizer") work nicely
        # as either complete code or a small clean project; route multi-component apps/systems
        # through the full multi-file project DAG.
        is_multi_file = not (
            re.search(r"\bsingle\s+script\b|\bone\s+file\b", text, re.IGNORECASE)
        )
        return CodingIntent(
            category=cat,
            is_project_generation=is_multi_file,
            languages=languages,
            frontend=frontend,
            backend=backend,
            databases=databases,
            ai_ml=ai_ml,
        )

    if _AUTOMATION_RE.search(text):
        return CodingIntent(
            category="automation",
            is_project_generation=False,
            languages=languages or ["python"],
            prompt_hint="Provide a clean, safe, ready-to-run script (including dry-run option for file changes), usage instructions, and example output.",
        )

    if _GENAI_RE.search(text):
        return CodingIntent(
            category="generative_ai",
            languages=languages,
            ai_ml=ai_ml,
        )

    if _AIML_RE.search(text):
        return CodingIntent(
            category="ai_ml",
            languages=languages,
            ai_ml=ai_ml,
        )

    if is_question and (languages or frontend or backend or databases or ai_ml or _CS_CONCEPTS_RE.search(text)):
        return CodingIntent(
            category="coding_question",
            languages=languages,
            frontend=frontend,
            backend=backend,
            databases=databases,
            ai_ml=ai_ml,
            prompt_hint="Answer directly and concisely with a clean code example and expected output when helpful.",
        )

    if languages or frontend or backend or databases or ai_ml or "```" in text:
        return CodingIntent(
            category="code_generation",
            languages=languages,
            frontend=frontend,
            backend=backend,
            databases=databases,
            ai_ml=ai_ml,
            prompt_hint="Provide clean, complete, working code in a properly tagged code block, plus a brief explanation and example input/output.",
        )

    return CodingIntent(category="none")
