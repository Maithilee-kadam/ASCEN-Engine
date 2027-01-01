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
    ("csharp", r"\bc#(?!\w)|\bcsharp\b|\.net\b|\basp\.net\b|\.cs\b"),
    ("cpp", r"\bc\+\+(?!\w)|\bcpp\b|\.cpp\b|\.hpp\b"),
    ("c", r"(?<!\+)\b(?:in|using|write|build|program)\s+c(?![+\w#])|\.c\b"),
    ("go", r"\bgolang\b|\bgo\s+(?:api|server|program|service|code|script|app|backend|http|gin|fiber)\b|(?:(?:\b(?:in|using|with|and)\s+)|(?:[+,]\s*))go\b(?!\s+(?:to|back|through|ahead|over|on|into|wrong|live))|\.go\b"),
    ("rust", r"\brust\b|\bcargo\b|\.rs\b"),
    ("php", r"\bphp\b|\blaravel\b|\.php\b"),
    ("ruby", r"\bruby\b|\brails\b|\.rb\b"),
    ("kotlin", r"\bkotlin\b|\.kt\b"),
    ("swift", r"\bswift\b|\bswiftui\b|\.swift\b"),
    ("dart", r"\bdart\b|\bflutter\b|\.dart\b"),
    ("r", r"\brscript\b|\b(?:in|using|write|build|program)\s+(?:an?\s+)?r\b|\br\s+(?:script|program|code)\b|\.r\b"),
    ("bash", r"\bbash\b|\bshell\s+script\b|\bsh\s+script\b|\.sh\b"),
    ("sql", r"\bsql\b|\bmysql\b|\bpostgres(?:ql)?\b|\bsqlite\b|\.sql\b"),
    ("html", r"\bhtml5?\b|\.html\b"),
    ("css", r"\bcss3?\b|\btailwind\b|\bbootstrap\b|\.css\b"),
]

SUPPORTED_FRONTENDS = [
    ("nextjs", r"\bnext\.?js\b"),
    ("vue", r"\bvue(?:\.?js)?\b"),
    ("angular", r"\bangular\b"),
    ("svelte", r"\bsvelte(?:kit)?\b"),
    ("react-vite", r"\breact\b|\bvite\b"),
    ("html-css-js", r"\bvanilla\s+js\b|\bhtml\s*(?:,|and|&|\+)\s*css\b"),
]

SUPPORTED_BACKENDS = [
    (
        "spring-boot",
        r"\bspring\s*boot\b|\bspring\s+data\b|\bjakarta\.persistence\b|\b@restcontroller\b|\b@springbootapplication\b|"
        r"\bjpa\s+(?:entit|repositor)|\bhibernate\b|"
        r"(?=[\s\S]*\bgradle\b)(?=[\s\S]*\b(?:entit(?:y|ies)|repositor(?:y|ies)|controllers?|rest\s+apis?)\b)",
    ),
    ("nestjs", r"\bnest\.?js\b"),
    ("fastapi", r"\bfastapi\b"),
    ("django", r"\bdjango\b"),
    ("flask", r"\bflask\b"),
    ("express", r"\bexpress(?:\.?js)?\b|\bnode\.?js\b"),
    ("aspnet-core", r"\basp\.net(?:\s*core)?\b"),
    ("laravel", r"\blaravel\b"),
    ("rust-web", r"\b(?:axum|actix[\s-]?web|rocket)\b|\brust\b.{0,35}\b(?:api|server|backend|web|http|rest|service|full[\s-]?stack)\b"),
    ("go-http", r"\bgolang\b|\bgin\b|\bfiber\b|(?:(?:\b(?:in|using|with|and)\s+)|(?:[+,]\s*))go\b(?!\s+(?:to|back|through|ahead|over|on|into|wrong|live))|\bgo\s+(?:api|server|backend|http|service)\b"),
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
_FULL_PROJECT_VERB_RE = re.compile(r"\b(create|build|rebuild|develop|generate|regenerate|re-generate|make|scaffold|implement|design\s+and\s+build)\b", re.IGNORECASE)
_FULL_PROJECT_NOUN_RE = re.compile(
    r"\b(management\s+system|full[\s-]?stack|e[\s-]?commerce|hospital\s+(?:app|application|system)|"
    r"task\s+management|task\s+tracker|to[\s-]?do\s+(?:app|list\s+app|application|web\s+app|project)|"
    r"expense\s+tracker|budget\s+tracker|habit\s+tracker|fitness\s+tracker|issue\s+tracker|bug\s+tracker|tracker\s+app|"
    r"(?:student|employee|admin|customer|user|patient|teacher|hr)\s+portal|portal\s+(?:app|web\s+app|system)|"
    r"notes?\s+(?:app|application)|note[\s-]?taking\s+app|weather\s+app|calculator\s+app|quiz\s+app|poll\s+app|"
    r"kanban\s+board|job\s+board|recipe\s+app|music\s+player|movie\s+app|calendar\s+app|reminder\s+app|"
    r"social\s+media\s+app|online\s+store|storefront|marketplace|forum\s+app|crm\s+(?:app|system)|erp\s+(?:app|system)|"
    r"lms\s+(?:app|system)|cms\s+(?:app|system)|pos\s+system|resume\s+analyzer|"
    r"question[\s-]?answering\s+(?:app|application|system)|"
    r"prediction\s+(?:project|app|application|system)|dashboard|rest\s+api|crud\s+(?:app|application|system|api)|"
    r"web\s+app(?:lication)?|complete\s+project|multi[\s-]?file\s+project|starter\s+project|"
    r"folder\s+structure\s+(?:and|with)\s+code|complete\s+folder\s+structure|"
    r"backend\s+and\s+frontend|frontend\s+and\s+backend|chatbot\s+(?:app|application|project)|"
    r"spring\s*boot|fastapi\s+(?:rest\s+)?api|django\s+(?:app|project|blog|api|website)|flask\s+(?:app|project|api|website)|"
    r"express\s+(?:rest\s+)?api|rag\s+application|file\s+organizer\s+(?:automation\s+)?project|automation\s+project|library\s+system|"
    r"inventory\s+system|booking\s+system|blog\s+(?:app|platform|website)|chat\s+(?:app|application))\b",
    re.IGNORECASE,
)
_QUESTION_PREFIX_RE = re.compile(r"^\s*(?:what\s+is|difference\s+between|when\s+should|how\s+do\s+i|why\s+is|which\s+is\s+better|can\s+you\s+explain)\b", re.IGNORECASE)
_NEGATIVE_BUILD_GUARD_RE = re.compile(
    r"\b(?:do\s+not|don't|dont|never|stop)\s+"
    r"(?:modify|regenerate|delete|overwrite|generate|build|create|scaffold|make|write)"
    r"(?:\s*(?:,|\bor\b|\band\b)\s*(?:modify|regenerate|delete|overwrite|generate|build|create|scaffold|make|write)){0,4}"
    r"\s+(?:another\s+|a\s+new\s+|the\s+|any\s+|a\s+)?(?:project|app|application|repo|repository|zip|codebase|website|files?)\b|"
    r"\bwithout\s+(?:modifying|regenerating|deleting|overwriting|generating)"
    r"\s+(?:another\s+|a\s+new\s+|any\s+|the\s+|a\s+)?(?:project|app|application|zip|files?)\b",
    re.IGNORECASE,
)
_INSPECTION_ONLY_RE = re.compile(
    r"^\s*(?:the\s+(?:rebuild|project|generation|zip|output)\s+is\s+(?:still\s+)?(?:incomplete|broken|missing|wrong)|"
    r"inspect\s+(?:the\s+)?(?:generated|existing|project)|"
    r"investigate\s+why|"
    r"trace\s+(?:the\s+)?(?:actual\s+)?(?:generation|rebuild|pipeline)|"
    r"identify\s+why|"
    r"root[\s-]?cause\s+(?:analysis|report)|"
    r"(?:perform|conduct|run|do|provide|write|give)\s+(?:a\s+|an\s+)?(?:complete|full|detailed|file-by-file|thorough|read-only)?[\s,-]*(?:implementation\s+)?(?:audit|inspection|review|report)\b|"
    r"audit\s+(?:the\s+)?(?:generated|existing|project|code|codebase|implementation)\b)",
    re.IGNORECASE,
)
_STANDALONE_NON_PROJECT_RE = re.compile(
    r"^\s*(?:please\s+|can\s+you\s+)?(?:generate|write|create|add|make|provide)\s+"
    r"(?:the\s+|a\s+|an\s+|some\s+)?(?:"
    r"(?:unit|integration|e2e|end[\s-]to[\s-]end|mock|automated|api|pytest|jest|junit|vitest)\s+tests?|"
    r"tests?\s+(?:for|suite)|test\s+suite|pytest|jest|junit|vitest|"
    r"dockerfile|docker[\s-]?compose(?:\s+(?:file|config|yaml|yml))?|"
    r"kubernetes(?:\s+(?:manifest|config|yaml|yml))?|k8s(?:\s+config)?|"
    r"github\s+actions|ci/cd(?:\s+pipeline|\s+config)?|nginx\s+config|terraform|helm\s+chart|"
    r"sql\s+quer(?:y|ies)|(?:mysql|postgres(?:ql)?|sqlite)\s+quer(?:y|ies)|"
    r"(?:complete\s+)?readme|api\s+doc(?:umentation)?|technical\s+doc(?:umentation)?|openapi\s+spec|swagger\s+doc"
    r")\b"
    r"|^\s*(?:please\s+|can\s+you\s+)?(?:fix|debug|resolve|troubleshoot)\s+(?:this|the|my|a|an)\b"
    r"|^\s*(?:please\s+|can\s+you\s+)?(?:optimi[sz]e|refactor|clean\s+up)\s+(?:this|the|my|a|an)\b",
    re.IGNORECASE,
)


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


_SNIPPET_ONLY_RE = re.compile(
    r"\b(?:only\s+(?:the\s+)?(?:function|method|class|interface|struct|snippet|query)|"
    r"just\s+(?:a|the)\s+(?:function|method|class|interface|struct|snippet|helper)|"
    r"helper\s+function|reusable\s+(?:function|class|module|library)|library\s+function|"
    r"without\s+(?:main|input|print|i/o|boilerplate))\b",
    re.IGNORECASE,
)


def _code_gen_hint(prompt: str, base_hint: str) -> str:
    if _SNIPPET_ONLY_RE.search(prompt or ""):
        return (
            f"{base_hint} The user asked specifically for a reusable function, class, library, or snippet — "
            "do NOT add unnecessary main()/input()/print() boilerplate, and clearly label it as a reusable snippet."
        )
    return (
        f"{base_hint} When a complete program is requested, make it runnable end-to-end with ALL required imports, "
        "entry point, actual invocation, edge-case/error handling, accurate API request/response schemas when applicable, "
        "and appropriate I/O — for standalone console programs, read input from stdin (or fall back to stdin if no CLI argument is passed) "
        "so clicking Run works without exiting on a missing CLI arg / Usage error (do not force stdout printing if the program legitimately writes files, updates a DB, exposes an API, "
        "or runs as a service). Preserve previous requirements and existing features when modifying prior code, and return "
        "the complete updated program when asked for updated code. If you provide alternative implementations, make every alternative "
        "a complete runnable program with input and output (or explicitly label a helper-only block as a non-standalone snippet). "
        "Do not claim the code was executed unless real execution output is attached; note accurate time/space complexity and limitations for algorithms. "
        "Briefly include Required Input (if any), Sample Input, and Expected Output."
    )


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
    is_standalone_task = bool(_STANDALONE_NON_PROJECT_RE.search(text))
    is_negated_or_inspect = bool(_NEGATIVE_BUILD_GUARD_RE.search(text)) or bool(
        _INSPECTION_ONLY_RE.search(text)
    )
    from app.router.classifier import is_image_generation_request

    is_image_req = is_image_generation_request(text)
    is_project_build = (
        has_build_verb
        and (has_proj_noun or has_multi_stack)
        and not is_image_req
        and not is_question
        and not is_standalone_task
        and not is_negated_or_inspect
    )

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

    if _DEBUG_RE.search(text) and not is_project_build:
        return CodingIntent(
            category="debugging",
            languages=languages,
            frontend=frontend,
            backend=backend,
            databases=databases,
            ai_ml=ai_ml,
            prompt_hint="Identify the root cause of the error, provide the complete corrected code in a fenced block with language tag, explain why the fix works, and suggest a test to verify it.",
        )

    if _OPTIMIZE_RE.search(text) and not is_project_build:
        return CodingIntent(
            category="code_optimization",
            languages=languages,
            frontend=frontend,
            backend=backend,
            databases=databases,
            ai_ml=ai_ml,
            prompt_hint="Provide the optimized version with time/space complexity comparison (before vs after) and explain each improvement.",
        )

    if _DOC_RE.search(text) and not is_project_build:
        return CodingIntent(
            category="documentation",
            languages=languages,
            frontend=frontend,
            backend=backend,
            databases=databases,
            ai_ml=ai_ml,
            prompt_hint="Generate clear, complete technical documentation with overview, prerequisites, installation, run commands, configuration, API endpoints, and usage examples.",
        )

    if _TEST_RE.search(text) and not is_project_build:
        return CodingIntent(
            category="testing",
            languages=languages,
            frontend=frontend,
            backend=backend,
            databases=databases,
            ai_ml=ai_ml,
            prompt_hint="Generate thorough, runnable unit/integration tests covering happy paths, edge cases, and error handling with clear assertions.",
        )

    if _DEPLOY_RE.search(text) and not is_project_build:
        return CodingIntent(
            category="deployment",
            languages=languages,
            frontend=frontend,
            backend=backend,
            databases=databases,
            ai_ml=ai_ml,
            prompt_hint="Provide secure, production-ready deployment configuration files (no hardcoded secrets, non-root containers, healthchecks, and clear run steps).",
        )

    if _DSA_RE.search(text) and not is_project_build:
        return CodingIntent(
            category="dsa",
            languages=languages,
            ai_ml=ai_ml,
            prompt_hint=_code_gen_hint(
                text,
                "Provide the optimal algorithm solution with clean code, concise intuition, example input/output walkthrough, and time & space complexity.",
            ),
        )

    if _SQL_RE.search(text) and not is_project_build:
        return CodingIntent(
            category="sql",
            languages=list(set(languages + ["sql"])),
            databases=databases,
            prompt_hint="Provide clean, standard SQL with explanation, sample schema/output, and indexing or performance notes.",
        )

    if _EXPLAIN_RE.search(text) and not is_project_build:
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
    if is_project_build:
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
            prompt_hint=_code_gen_hint(
                text,
                "Provide clean, complete, working code in a properly tagged code block preserving the user's requested language and constraints.",
            ),
        )

    return CodingIntent(category="none")
