const COPY_ARTIFACT_RE =
  /^(python|py|javascript|js|typescript|ts|java|sql|html|css|json|bash|sh|shell|zsh|c|cpp|c\+\+|csharp|cs|go|golang|rust|rs|php|ruby|rb|kotlin|kt|swift|yaml|yml|xml|markdown|md|plaintext|text|code)\s*svg\s*copy$/i;

const CANONICAL_LANG = {
  py: 'python',
  js: 'javascript',
  ts: 'typescript',
  sh: 'bash',
  shell: 'bash',
  zsh: 'bash',
  'c++': 'cpp',
  cs: 'csharp',
  golang: 'go',
  rs: 'rust',
  rb: 'ruby',
  kt: 'kotlin',
  yml: 'yaml',
  md: 'markdown',
  text: 'plaintext',
  code: '',
};

const SAFE_NAMED_ENTITIES = {
  '&nbsp;': ' ',
  '&apos;': "'",
  '&quot;': '"',
  '&ndash;': '–',
  '&mdash;': '—',
  '&hellip;': '…',
};

const CODE_LINE_HINT_RE =
  /^(\s+(?=\S)|def\s+\w+|class\s+\w+|import\s+\w+|from\s+\w+\s+import|return\b|for\s+\w+|while\s*\(|if\s+.*:|elif\s+|else:|try:|except\b|finally:|with\s+|async\s+def|function\s+\w+|const\s+\w+|let\s+\w+|var\s+\w+|public\s+|private\s+|SELECT\s+|INSERT\s+|UPDATE\s+|DELETE\s+|CREATE\s+TABLE|ALTER\s+TABLE|@|\{|\}|\/\/|#include\b|package\s+\w+|print\(|console\.log\()/i;

function decodeSafeEntities(segment) {
  if (!segment || !segment.includes('&')) return segment;
  let out = segment;
  // Unwrap accidental double-encoding of space entity once (e.g., &amp;#x20; -> &#x20;)
  out = out.replace(/&amp;(#(?:x[0-9a-fA-F]+|\d+);|nbsp;|apos;|quot;|ndash;|mdash;|hellip;)/g, '&$1');

  // Named safe entities
  out = out.replace(/&(nbsp|apos|quot|ndash|mdash|hellip);/gi, (match) => {
    const key = match.toLowerCase();
    return SAFE_NAMED_ENTITIES[key] ?? match;
  });

  // Safe numeric entities (space, NBSP, ASCII apostrophe/quote/dash/etc., printable punctuation)
  out = out.replace(/&#x([0-9a-fA-F]+);/g, (match, hex) => {
    const cp = parseInt(hex, 16);
    if (cp === 0x20 || cp === 0xa0) return ' ';
    if (cp === 0x27) return "'";
    if (cp === 0x22) return '"';
    if (cp === 0x2d) return '-';
    if (cp === 0x2013) return '–';
    if (cp === 0x2014) return '—';
    if (cp === 0x2026) return '…';
    return match;
  });

  out = out.replace(/&#(\d+);/g, (match, dec) => {
    const cp = parseInt(dec, 10);
    if (cp === 32 || cp === 160) return ' ';
    if (cp === 39) return "'";
    if (cp === 34) return '"';
    if (cp === 45) return '-';
    if (cp === 8211) return '–';
    if (cp === 8212) return '—';
    if (cp === 8230) return '…';
    return match;
  });

  return out;
}

function unescapeProseMarkdown(text) {
  let out = decodeSafeEntities(text);

  // Escaped bold: \*\*text\*\* -> **text** (supports ** inside? no, keeps conservative pairs)
  out = out.replace(/\\\*\\\*(?!\s)([^\n]+?)(?<!\s)\\\*\\\*/g, '**$1**');
  out = out.replace(/\\\_\\\_(?!\s)([^\n]+?)(?<!\s)\\\_\\\_/g, '__$1__');

  // Escaped italic: \*text\* -> *text* (requires BOTH opening and closing \*, so \*args stays literal)
  out = out.replace(/(?<![\\\w])\\\*(?!\s|\*)([^\n*]+?)(?<!\s|\*)\\\*(?!\*)/g, '*$1*');

  // Escaped inline code when paired: \`code\` -> `code`
  out = out.replace(/\\`([^`\n]+?)\\`/g, '`$1`');

  // Escaped markdown link: \[label\](https://...) -> [label](https://...)
  out = out.replace(/\\\[([^\]\n]+)\\\]\((https?:\/\/[^\s)]+)\)/g, '[$1]($2)');

  return out;
}

function transformOutsideInlineCode(line) {
  // Preserve legitimate inline `code` spans untouched!
  const parts = line.split(/(`[^`\n]+`)/g);
  return parts
    .map((part) => {
      if (part.startsWith('`') && part.endsWith('`') && part.length >= 2) {
        return part;
      }
      return unescapeProseMarkdown(part);
    })
    .join('');
}

function normalizeProseLine(rawLine) {
  let line = rawLine;

  // Escaped fenced code block markers (handled by caller too, kept as safety)
  const fenceEsc = line.match(/^(\s*)\\`\\`\\`([a-zA-Z0-9_.-]*)\s*$/);
  if (fenceEsc) {
    return `${fenceEsc[1]}\`\`\`${fenceEsc[2]}`;
  }

  // Escaped headings: \### Heading -> ### Heading
  line = line.replace(/^(\s*)\\(#{1,6})(?=\s)/, '$1$2');
  // Escaped repeated hashes: \#\#\# Heading -> ### Heading
  line = line.replace(/^(\s*)((?:\\#){1,6})(?=\s)/, (_, ws, hashes) => `${ws}${hashes.replace(/\\/g, '')}`);

  // Escaped horizontal rule: \-\-\- -> ---
  if (/^\s*(?:\\-){3,}\s*$/.test(line)) {
    return '---';
  }

  // Escaped unordered list marker: \- item / \* item / \+ item
  line = line.replace(/^(\s*)\\([-*+])(\s+)/, '$1$2$3');

  // Escaped ordered list marker: 1\. item -> 1. item
  line = line.replace(/^(\s*\d+)\\\.(\s+)/, '$1.$2');

  // Escaped blockquote marker: \> quote -> > quote
  line = line.replace(/^(\s*)\\>(\s*)/, '$1>$2');

  return transformOutsideInlineCode(line);
}

/**
 * Normalizes AI response Markdown before rendering with react-markdown:
 * - Decodes safe HTML entities (e.g., &#x20;, &nbsp;, &#39;) in prose only.
 * - Unescapes clearly escaped Markdown formatting (e.g., \*\*bold\*\*, \### Heading)
 *   outside fenced and inline code blocks without touching legitimate code literals.
 * - Cleans accidental copied header artifacts such as "pythonsvgCopy" above code blocks.
 * - Preserves streaming/incomplete fenced code blocks cleanly.
 */
export function normalizeMarkdown(rawInput) {
  if (!rawInput || typeof rawInput !== 'string') return '';

  const text = rawInput.replace(/\r\n?/g, '\n');
  const lines = text.split('\n');
  const out = [];

  let inFence = false;
  let fenceChar = '`';
  let fenceLen = 3;
  let syntheticFence = false;

  for (let i = 0; i < lines.length; i += 1) {
    const rawLine = lines[i];

    // Inside a synthetic fence created from a bare "pythonsvgCopy" artifact:
    // close cleanly before obvious Markdown prose returns.
    if (inFence && syntheticFence) {
      const trimmed = rawLine.trim();
      const prevBlank = i > 0 && lines[i - 1].trim() === '';
      if (
        prevBlank &&
        trimmed &&
        !CODE_LINE_HINT_RE.test(rawLine) &&
        (/^(?:#{1,6}\s|\\#{1,6}\s|[-*+]\s|\d+\.\s|>\s|\*\*|\\\*\\\*)/.test(trimmed) ||
          /^[A-Z][a-z]+(?:\s+[a-zA-Z]+){2,}/.test(trimmed))
      ) {
        out.push('```');
        inFence = false;
        syntheticFence = false;
        out.push(normalizeProseLine(rawLine));
        continue;
      }
      out.push(rawLine);
      continue;
    }

    // Check for standard or escaped fenced code delimiters
    const decodedEdge = rawLine.replace(/\\`/g, '`');
    const openMatch = !inFence
      ? decodedEdge.match(/^(\s*)(`{3,}|~{3,})([a-zA-Z0-9_+#.-]*)(.*)$/)
      : null;

    if (!inFence && openMatch && (/^(\s*)\\`/.test(rawLine) || /^(\s*)(`{3,}|~{3,})/.test(rawLine))) {
      const [, ws, marks, langRaw, rest] = openMatch;
      const cleanLang = (langRaw || '').replace(/svgcopy$/i, '');
      const canonical = CANONICAL_LANG[cleanLang.toLowerCase()] ?? cleanLang;
      inFence = true;
      syntheticFence = false;
      fenceChar = marks[0];
      fenceLen = marks.length;
      out.push(`${ws}${marks}${canonical}${rest ? '' : ''}`);
      continue;
    }

    if (inFence) {
      const closeRe = new RegExp(`^\\s*${fenceChar}{${fenceLen},}\\s*$`);
      if (closeRe.test(decodedEdge)) {
        inFence = false;
        out.push(fenceChar.repeat(fenceLen));
      } else {
        out.push(rawLine);
      }
      continue;
    }

    // Handle standalone copied header artifact lines like "pythonsvgCopy"
    const trimmed = decodeSafeEntities(rawLine).trim();
    const copyMatch = trimmed.match(COPY_ARTIFACT_RE);
    if (copyMatch) {
      const langKey = copyMatch[1].toLowerCase();
      const canonical = CANONICAL_LANG[langKey] ?? langKey;
      // Peek at next non-empty line
      let nextIdx = i + 1;
      while (nextIdx < lines.length && lines[nextIdx].trim() === '') nextIdx += 1;
      const nextLine = nextIdx < lines.length ? lines[nextIdx] : '';
      const nextTrim = nextLine.trim();

      // If next line is already a code fence, just drop the stray "pythonsvgCopy" artifact!
      if (/^(?:\\`{3,}|(?:\\`){3,}|`{3,}|~{3,})/.test(nextTrim)) {
        continue;
      }
      // If next line looks like bare code, wrap it cleanly inside a fenced code block
      if (nextTrim && CODE_LINE_HINT_RE.test(nextLine)) {
        inFence = true;
        syntheticFence = true;
        fenceChar = '`';
        fenceLen = 3;
        out.push(`\`\`\`${canonical}`);
        continue;
      }
      // Otherwise skip the stray UI copy artifact
      continue;
    }

    out.push(normalizeProseLine(rawLine));
  }

  if (inFence && syntheticFence) {
    out.push('```');
  }

  return out.join('\n');
}
