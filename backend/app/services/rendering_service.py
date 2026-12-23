import html
import re


class RenderingService:
    """Extracts and wraps generated HTML/CSS previews for safe sandboxed iframe display."""

    HTML_FENCE_RE = re.compile(r"```html\s*(.*?)```", re.DOTALL | re.IGNORECASE)
    DANGEROUS_ATTR_RE = re.compile(r"<meta[^>]+http-equiv[^>]*>", re.IGNORECASE)

    def extract_html_artifact(self, text: str) -> str | None:
        match = self.HTML_FENCE_RE.search(text or "")
        if match:
            snippet = match.group(1).strip()
            return self.build_preview_document(snippet)
        return None

    def build_preview_document(self, content: str, title: str = "Generated Preview") -> str:
        cleaned = self.DANGEROUS_ATTR_RE.sub("", content or "")
        csp = (
            "<meta http-equiv=\"Content-Security-Policy\" "
            "content=\"default-src 'none'; style-src 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src https://fonts.gstatic.com data:; script-src 'unsafe-inline'; "
            "img-src data: https:;\">"
        )
        safe_title = html.escape(title)
        if "<html" in cleaned.lower():
            if "<head>" in cleaned.lower():
                return re.sub(
                    r"<head>",
                    f"<head>{csp}",
                    cleaned,
                    count=1,
                    flags=re.IGNORECASE,
                )
            return f"{csp}\n{cleaned}"

        return (
            "<!DOCTYPE html>\n"
            "<html lang=\"en\">\n"
            "<head>\n"
            "  <meta charset=\"UTF-8\">\n"
            "  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1.0\">\n"
            f"  {csp}\n"
            f"  <title>{safe_title}</title>\n"
            "  <style>body{font-family:system-ui,-apple-system,sans-serif;margin:0;padding:24px;color:#0f172a;background:#fff;}</style>\n"
            "</head>\n"
            f"<body>\n{cleaned}\n</body>\n"
            "</html>"
        )


rendering_service = RenderingService()
