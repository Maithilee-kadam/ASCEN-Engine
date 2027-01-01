import re

# Match genuine coding intent (avoid misclassifying normal chat containing words like "class" or "bug")
CODE_KEYWORDS = re.compile(
    r"(```|"
    r"\b(?:write|create|build|fix|debug|refactor|review|optimize|implement|explain|generate|develop|scaffold)\b.{0,50}"
    r"\b(?:code|script|function|class|method|api|endpoint|query|component|program|algorithm|regex|dockerfile|html|css|sql|python|javascript|typescript|react|vite|fastapi|spring\s*boot|java|system|application|app)\b|"
    r"\b(?:python|javascript|typescript|fastapi|reactjs|spring\s*boot|dockerfile|sqlalchemy|regex|stack\s*trace|syntax\s*error|type\s*error|null\s*pointer)\b|"
    r"\b(?:build a website|landing page|web app|html page|sql query|unit test|pull request)\b|"
    r"\.(?:py|js|jsx|ts|tsx|sql|html|css|java|cpp|go|rs|xml)\b)",
    re.IGNORECASE,
)

FULL_PROJECT_KEYWORDS = re.compile(
    r"\b(?:create|build|rebuild|develop|generate|regenerate|re-generate|make|scaffold|implement)\b.{0,80}"
    r"\b(?:management\s+system|full[\s-]?stack|web\s+application|spring\s*boot|django|flask|rest\s*api\s+with|crud\s+app(?:lication)?|crud\s+system|"
    r"to[\s-]?do\s+app|expense\s+tracker|budget\s+tracker|task\s+tracker|student\s+portal|employee\s+portal|admin\s+portal|notes?\s+app|"
    r"folder\s+structure\s+(?:and|with)\s+code|backend\s+and\s+frontend|frontend\s+and\s+backend|"
    r"react\s+(?:vite\s+)?and\s+(?:spring|fastapi|django|flask|express)|complete\s+project|starter\s+project|multi[\s-]?file\s+project)\b",
    re.IGNORECASE,
)

DEBUG_KEYWORDS = re.compile(
    r"\b(?:debug|fix\s+(?:this|the|my)|error|exception|traceback|stack\s*trace|syntax\s*error|type\s*error|null\s*pointer|not\s+working|failing|crash|bug\s+in)\b",
    re.IGNORECASE,
)

EXPLAIN_KEYWORDS = re.compile(
    r"^\s*(?:explain|what\s+does|how\s+does|walk\s+me\s+through|why\s+does|describe)\b",
    re.IGNORECASE,
)

QUESTION_KEYWORDS = re.compile(
    r"^\s*(?:what\s+is|difference\s+between|when\s+should|how\s+do\s+i|can\s+you\s+tell|which\s+is\s+better)\b",
    re.IGNORECASE,
)

REASONING_KEYWORDS = re.compile(
    r"\b(analyze|compare|evaluate|prove|derive|calculate|solve|step by step|strategy|trade-off|"
    r"architecture|design a system|pros and cons|equation|logic puzzle|reason through)\b",
    re.IGNORECASE,
)

# Matches natural-language image generation requests including adjectives/ordinals
# such as "Generate a beautiful image of flowers", "Generate another image of...",
# "Generate a third image of a modern city", "Draw me a sunset", etc.
IMAGE_GEN_KEYWORDS = re.compile(
    r"(?:"
    r"\b(?:generate|create|make|render|produce|paint|sketch|draw|design|illustrate)\b"
    r"(?:\s+(?:me|us|for\s+me))?"
    r"(?:\s+(?:a|an|the|another|one\s+more|one|second|third|fourth|fifth|new|next|"
    r"beautiful|stunning|realistic|colorful|cute|minimalist|modern|vintage|vivid|"
    r"detailed|high[- ]quality|artistic|simple|clean|scenic|photorealistic|digital|"
    r"fantasy|cinematic|cute|bright|dark|abstract|futuristic|amazing|pretty|nice|"
    r"lovely|gorgeous|awesome|cool|small|large|wide|vertical|horizontal)){0,6}"
    r"\s+(?:image|picture|photo|photograph|illustration|artwork|drawing|painting|portrait|poster|banner|logo|icon|wallpaper|graphic|scene|sketch)s?\b"
    r"|"
    r"\b(?:draw|illustrate|sketch|paint)\s+(?:a|an|the|me|my|some)\b"
    r"|"
    r"\b(?:logo|poster|artwork|illustration|photo|picture|image)\s+(?:of|for|showing|depicting)\b"
    r")",
    re.IGNORECASE,
)

_IMAGE_VERB_GROUP = r"(?:generate|create|make|render|produce|paint|sketch|draw|design|illustrate)"
_IMAGE_NOUN_GROUP = (
    r"(?:image|picture|photo|photograph|illustration|artwork|drawing|painting|"
    r"portrait|poster|banner|logo|icon|wallpaper|graphic|scene|sketch|mockup|render)"
)

_LEADING_IMAGE_GEN_RE = re.compile(
    r"^\s*(?:please\s+|can\s+you\s+|could\s+you\s+|i\s+want\s+(?:you\s+)?to\s+|help\s+me\s+)?"
    rf"(?:{_IMAGE_VERB_GROUP}\b"
    r"(?:\s+(?:me|us|for\s+me))?"
    r"(?:\s+(?:a|an|the|another|one\s+more|one|second|third|fourth|fifth|new|next|"
    r"beautiful|stunning|realistic|colorful|cute|minimalist|modern|vintage|vivid|"
    r"detailed|high[- ]quality|artistic|simple|clean|scenic|photorealistic|digital|"
    r"fantasy|cinematic|bright|dark|abstract|futuristic|amazing|pretty|nice|"
    r"lovely|gorgeous|awesome|cool|small|large|wide|vertical|horizontal|ui|ux|3d|flat|sleek)\b){0,6}"
    rf"\s+{_IMAGE_NOUN_GROUP}s?\b"
    r"|(?:draw|illustrate|sketch|paint)\s+(?:a|an|the|me|my|some)\b"
    r"|(?:logo|poster|artwork|illustration|photo|picture|image|wallpaper|banner|portrait)\s+(?:of|for|showing|depicting)\b)",
    re.IGNORECASE,
)

_PROJECT_BUILD_PREFIX_RE = re.compile(
    r"^\s*(?:please\s+|can\s+you\s+|could\s+you\s+)?"
    r"(?:build|create|develop|scaffold|implement|rebuild|regenerate|re-generate|make|write)\s+"
    r"(?:a\s+|an\s+|the\s+|me\s+a\s+)?(?:complete\s+|full[\s-]?stack\s+|simple\s+|modern\s+|new\s+|responsive\s+)*"
    r"(?:web\s+app(?:lication)?|app(?:lication)?|website|site|management\s+system|system|portal|platform|"
    r"dashboard|crud\s+app|e[\s-]?commerce|backend|frontend|api|rest\s+api|react|vite|next\.?js|vue|angular|"
    r"django|flask|fastapi|spring\s*boot|express|node\.?js|python|java)\b",
    re.IGNORECASE,
)

_IMAGE_PREFIX_RE = re.compile(
    r"^\s*(?:please\s+|can\s+you\s+|could\s+you\s+|i\s+want\s+(?:you\s+)?to\s+|help\s+me\s+)?"
    rf"{_IMAGE_VERB_GROUP}\b"
    r"(?:\s+(?:me|us|for\s+me))?"
    r"(?:\s+(?:a|an|the|another|one\s+more|one|second|third|fourth|fifth|new|next)\b)?"
    rf"(?:\s+(?P<pre>(?:[a-zA-Z0-9-]+\s+){{0,4}})(?P<asset>{_IMAGE_NOUN_GROUP})s?\b)?"
    r"(?:\s+(?P<prep>of|for|showing|depicting|with|featuring)\b)?\s*",
    re.IGNORECASE,
)

_GENERIC_IMAGE_ASSETS = frozenset({"image", "picture", "photo", "photograph", "scene", "render"})

COMPLEX_PLAN_KEYWORDS = re.compile(
    r"\b(plan|roadmap|multi-step|break down|workflow|and then|also create|step 1|project plan|"
    r"research and|compare and write|summarize and)\b",
    re.IGNORECASE,
)

WEBSITE_RENDER_KEYWORDS = re.compile(
    r"\b(build a website|landing page|html page|web page|portfolio site|preview ui)\b",
    re.IGNORECASE,
)


def is_full_project_goal(prompt: str) -> bool:
    """Returns True when the user asks to generate a complete multi-file application."""
    from app.agent.coding_classifier import (
        _INSPECTION_ONLY_RE,
        _NEGATIVE_BUILD_GUARD_RE,
        classify_coding_request,
    )

    text = (prompt or "").strip()
    if not text:
        return False
    # Never hijack explicit image generation requests (e.g. "Generate an image of a futuristic AI dashboard")
    if is_image_generation_request(text):
        return False
    # Never hijack explicit "do not generate another project" or root-cause inspection requests
    if _NEGATIVE_BUILD_GUARD_RE.search(text) or _INSPECTION_ONLY_RE.search(text):
        return False
    # Single-page portfolio/landing page websites keep the existing lightweight HTML website builder
    if re.search(r"\b(portfolio|landing page|personal site|one[- ]page|single[- ]page)\b", text, re.IGNORECASE) and not re.search(r"\b(react|vite|next\.?js|vue|angular|spring\s*boot|fastapi|django|flask|express|mysql|postgres|mongodb|sqlite)\b", text, re.IGNORECASE):
        return False
    intent = classify_coding_request(text)
    if intent.is_project_generation:
        return True
    if EXPLAIN_KEYWORDS.search(text) or QUESTION_KEYWORDS.search(text):
        return False
    return bool(FULL_PROJECT_KEYWORDS.search(text))


def classify_code_intent(prompt: str) -> str:
    """Classifies coding requests into granular development intents."""
    from app.agent.coding_classifier import classify_coding_request

    intent = classify_coding_request(prompt)
    if intent.is_project_generation:
        return "full_project"
    if intent.category == "code_explanation":
        return "explanation"
    if intent.category == "coding_question":
        return "question"
    if intent.category in ("code_generation", "dsa", "sql", "automation", "testing", "documentation", "deployment"):
        return "snippet"
    return intent.category


def is_image_generation_request(prompt: str, explicit_mode: str = "auto") -> bool:
    if explicit_mode == "image":
        return True
    text = (prompt or "").strip()
    if not text:
        return False
    # Avoid treating pure conceptual questions ("what is an image of a tree?") as image generation.
    if QUESTION_KEYWORDS.search(text) or EXPLAIN_KEYWORDS.search(text):
        return False
    # Explicit leading image requests (e.g. "Generate a image modern futuristic AI dashboard design...")
    # must always route to image generation even if the visual subject mentions "dashboard", "React", etc.
    if _LEADING_IMAGE_GEN_RE.search(text):
        # Still guard against "Generate a React component to display a photo gallery" or
        # "Create an HTML SVG icon" where code/markup is requested directly.
        if re.search(r"\b(?:html|css|svg|canvas|component|endpoint|script|function|class)\b", text, re.IGNORECASE) and not re.search(
            r"^\s*(?:please\s+|can\s+you\s+|could\s+you\s+)?"
            rf"{_IMAGE_VERB_GROUP}\b(?:\s+(?:me|us|for\s+me))?"
            r"(?:\s+(?:a|an|the|another|one\s+more|one|second|third|fourth|fifth|new|next|"
            r"beautiful|stunning|realistic|colorful|cute|minimalist|modern|vintage|vivid|"
            r"detailed|high[- ]quality|artistic|simple|clean|scenic|photorealistic|digital|"
            r"fantasy|cinematic|bright|dark|abstract|futuristic|ui|ux|3d|flat|sleek)\b){0,5}"
            r"\s+(?:image|picture|photo|photograph|illustration|artwork|drawing|painting|portrait|wallpaper)\b",
            text,
            re.IGNORECASE,
        ):
            return False
        return True
    # Guard against software build prompts that only mention images/logos in a secondary clause
    # (e.g. "Build a React dashboard app and include a logo generator" / "with image upload").
    if _PROJECT_BUILD_PREFIX_RE.search(text):
        return False
    if re.search(r"\b(?:html|css|svg|react|canvas|python|fastapi|spring\s*boot)\b", text, re.IGNORECASE) and not re.search(r"\b(?:generate|create|render|make)\b.{0,30}\b(?:image|photo|picture|illustration|artwork)\b", text, re.IGNORECASE):
        return False
    return bool(IMAGE_GEN_KEYWORDS.search(text))


def extract_image_prompt(prompt: str) -> str:
    """Extracts a clean visual subject prompt from a natural-language image request."""
    text = " ".join((prompt or "").strip().split())
    if not text:
        return ""
    # Preserve descriptive style adjectives if the user wrote e.g. "Generate a beautiful image of flowers"
    adj_match = re.search(
        r"\b(beautiful|stunning|realistic|colorful|cute|minimalist|modern|vintage|vivid|"
        r"detailed|high[- ]quality|artistic|cinematic|photorealistic|digital|abstract|futuristic|scenic)\b",
        text,
        re.IGNORECASE,
    )
    m = _IMAGE_PREFIX_RE.match(text)
    pre = (m.group("pre") or "").strip() if m else ""
    asset = (m.group("asset") or "").strip().lower() if m else ""
    prep = (m.group("prep") or "").strip().lower() if m else ""
    stripped = _IMAGE_PREFIX_RE.sub("", text).strip(" .,:;!?")
    # Strip a stray leading article left over when a subject phrase starts with "of a ..."
    if prep == "of":
        stripped = re.sub(r"^(?:a|an)\s+", "", stripped, flags=re.IGNORECASE).strip()
    if len(stripped) < 3:
        return text
    if asset and asset not in _GENERIC_IMAGE_ASSETS and asset not in stripped.lower():
        joiner = prep if prep in ("of", "for", "showing", "depicting", "with", "featuring") else "of"
        prefix = f"{pre} {asset}".strip() if pre else asset
        stripped = f"{prefix} {joiner} {stripped}"
    if adj_match and adj_match.group(1).lower() not in stripped.lower():
        return f"{adj_match.group(1).lower()} {stripped}"
    return stripped


def classify_capability(
    prompt: str,
    has_images: bool = False,
    has_documents: bool = False,
    explicit_mode: str = "auto",
) -> str:
    """Classifies user intent into a routing capability without spending an API call."""
    text = (prompt or "").strip()

    if explicit_mode == "image":
        return "image_generation"
    if has_images:
        return "vision"
    if is_image_generation_request(text, explicit_mode=explicit_mode):
        return "image_generation"
    if CODE_KEYWORDS.search(text) or is_full_project_goal(text):
        return "code"
    if REASONING_KEYWORDS.search(text) or has_documents:
        return "reasoning"
    return "chat"


def is_complex_request(prompt: str, explicit_mode: str = "auto") -> bool:
    if explicit_mode == "plan":
        return True
    text = (prompt or "").strip()
    if len(text) > 220 and ("\n" in text or ";" in text):
        return True
    if COMPLEX_PLAN_KEYWORDS.search(text):
        return True
    # Detect multiple distinct action clauses ("X and also Y")
    if re.search(
        r"\b(and also|then create|then write|then summarize|additionally|furthermore)\b",
        text,
        re.IGNORECASE,
    ):
        return True
    return False


def wants_html_preview(prompt: str) -> bool:
    return bool(WEBSITE_RENDER_KEYWORDS.search(prompt or ""))
