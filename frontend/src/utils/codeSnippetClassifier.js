/**
 * Universal structural classifier for fenced code blocks in AI Chat.
 *
 * Determines whether a code block is a standalone runnable program or a
 * function/class/interface/library snippet that needs a caller / entry point.
 *
 * Zero hardcoded problem names, zero external dependencies, fast O(n) scan.
 */

function stripCommentsAndStrings(code, style) {
  let out = '';
  let i = 0;
  const n = code.length;
  while (i < n) {
    const ch = code[i];
    const next = code[i + 1];
    // Line comments
    if ((style === 'c' || style === 'php') && ch === '/' && next === '/') {
      while (i < n && code[i] !== '\n') i++;
      continue;
    }
    if ((style === 'hash' || style === 'php') && ch === '#') {
      while (i < n && code[i] !== '\n') i++;
      continue;
    }
    // Block comments
    if ((style === 'c' || style === 'php') && ch === '/' && next === '*') {
      i += 2;
      while (i < n && !(code[i] === '*' && code[i + 1] === '/')) {
        if (code[i] === '\n') out += '\n';
        i++;
      }
      i += 2;
      continue;
    }
    // Strings
    if (ch === '"' || ch === "'" || (style === 'c' && ch === '`')) {
      const q = ch;
      out += '""';
      i++;
      while (i < n) {
        if (code[i] === '\\') {
          i += 2;
          continue;
        }
        if (code[i] === q) {
          i++;
          break;
        }
        if (code[i] === '\n') out += '\n';
        i++;
      }
      continue;
    }
    out += ch;
    i++;
  }
  return out;
}

function isPythonSnippet(code) {
  // Strip triple-quoted strings crudely so docstrings don't confuse column-0 check
  const cleaned = code.replace(/("""|''')[\s\S]*?\1/g, '""');
  const lines = cleaned.split(/\r?\n/);
  let hasDefOrClass = false;
  let hasTopLevelExec = false;

  for (const rawLine of lines) {
    const stripped = rawLine.trim();
    if (!stripped || stripped.startsWith('#')) continue;
    // Skip indented lines (inside def/class/if/etc.)
    if (/^[ \t]/.test(rawLine)) continue;
    if (/^(?:import|from)\s+/.test(stripped)) continue;
    if (stripped.startsWith('@')) continue;
    if (/^(?:async\s+)?def\s+\w+\s*\(|^class\s+\w+\b/.test(stripped)) {
      hasDefOrClass = true;
      continue;
    }
    // Any other column-0 line is executable top-level code (including `if __name__`, calls, prints, assignments)
    hasTopLevelExec = true;
    break;
  }
  return hasDefOrClass && !hasTopLevelExec;
}

function isJsTsSnippet(code) {
  const cleaned = stripCommentsAndStrings(code, 'c');
  let depth = 0;
  let hasDef = false;
  let hasTopLevelExec = false;
  let inDeclHeader = false;
  let skipNextStmtLine = false;

  const lines = cleaned.split(/\r?\n/);
  for (const rawLine of lines) {
    const line = rawLine.trim();
    const startDepth = depth;

    if (startDepth === 0 && line) {
      const noExport = line.replace(/^export\s+(?:default\s+)?/, '');
      if (
        /^(?:import\b|type\s+\w+\s*=|interface\s+\w+|declare\s+)/.test(noExport) ||
        /^use\s+strict/.test(noExport)
      ) {
        // Pure import/type declaration
        skipNextStmtLine = false;
      } else if (
        /^(?:async\s+)?function\b/.test(noExport) ||
        /^(?:abstract\s+)?class\b/.test(noExport) ||
        /^(?:const|let|var)\s+[A-Za-z_$][\w$]*\s*(?::[^=]+)?=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>/.test(noExport) ||
        /^(?:const|let|var)\s+[A-Za-z_$][\w$]*\s*(?::[^=]+)?=\s*(?:async\s+)?function\b/.test(noExport) ||
        /^module\.exports\s*=/.test(line)
      ) {
        hasDef = true;
        inDeclHeader = true;
      } else if (/^[}\]);,]+$/.test(line)) {
        // Closing braces of a declaration
        inDeclHeader = false;
      } else if (line.startsWith('export ') && /\{\s*[\w,\s]*\}\s*;?$/.test(line)) {
        hasDef = true;
      } else {
        hasTopLevelExec = true;
      }
    }

    for (const ch of line) {
      if (ch === '{') depth++;
      else if (ch === '}') depth = Math.max(0, depth - 1);
    }
    if (depth === 0 && !skipNextStmtLine && inDeclHeader && line.endsWith('}')) {
      inDeclHeader = false;
    }
  }
  return hasDef && !hasTopLevelExec;
}

function isRubySnippet(code) {
  const lines = code.split(/\r?\n/);
  let depth = 0;
  let hasDefOrClass = false;
  let hasTopLevelExec = false;

  for (const rawLine of lines) {
    const line = rawLine.trim();
    if (!line || line.startsWith('#')) continue;
    if (depth === 0) {
      if (/^(?:require|require_relative|include|extend)\b/.test(line)) continue;
      if (/^(?:def|class|module)\s+/.test(line)) {
        hasDefOrClass = true;
        depth++;
        continue;
      }
      if (/^end\b/.test(line)) continue;
      hasTopLevelExec = true;
      break;
    } else {
      if (/^(?:def|class|module|if|unless|case|while|until|for|begin|do)\b/.test(line) || /\bdo(?:\s*\|[^|]*\|)?\s*$/.test(line)) {
        depth++;
      } else if (/^end\b/.test(line)) {
        depth = Math.max(0, depth - 1);
      }
    }
  }
  return hasDefOrClass && !hasTopLevelExec;
}

function isPhpSnippet(code) {
  const cleaned = stripCommentsAndStrings(code.replace(/<\?(?:php)?|\?>/gi, ''), 'php');
  let depth = 0;
  let hasDef = false;
  let hasTopLevelExec = false;
  for (const rawLine of cleaned.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line) continue;
    if (depth === 0) {
      if (/^(?:namespace|use|declare)\b/.test(line)) continue;
      if (/^(?:(?:abstract|final)\s+)?(?:class|interface|trait|enum|function)\s+/.test(line)) {
        hasDef = true;
      } else if (!/^[}\];]+$/.test(line)) {
        hasTopLevelExec = true;
        break;
      }
    }
    for (const ch of line) {
      if (ch === '{') depth++;
      else if (ch === '}') depth = Math.max(0, depth - 1);
    }
  }
  return hasDef && !hasTopLevelExec;
}

function isBashSnippet(code) {
  const lines = code.split(/\r?\n/);
  let depth = 0;
  let hasFunc = false;
  let hasTopLevelExec = false;
  for (const rawLine of lines) {
    const line = rawLine.trim();
    if (!line || line.startsWith('#')) continue;
    if (depth === 0) {
      if (/^(?:function\s+\w+|[A-Za-z_]\w*\s*\(\s*\)\s*\{)/.test(line)) {
        hasFunc = true;
      } else if (!/^[{}]+$/.test(line)) {
        hasTopLevelExec = true;
        break;
      }
    }
    for (const ch of line) {
      if (ch === '{') depth++;
      else if (ch === '}') depth = Math.max(0, depth - 1);
    }
  }
  return hasFunc && !hasTopLevelExec;
}

function isRSnippet(code) {
  const lines = code.split(/\r?\n/);
  let depth = 0;
  let hasFunc = false;
  let hasTopLevelExec = false;
  for (const rawLine of lines) {
    const line = rawLine.trim();
    if (!line || line.startsWith('#')) continue;
    if (depth === 0) {
      if (/^[A-Za-z_][\w.]*\s*<-\s*function\s*\(/.test(line)) {
        hasFunc = true;
      } else if (!/^[{}]+$/.test(line)) {
        hasTopLevelExec = true;
        break;
      }
    }
    for (const ch of line) {
      if (ch === '{') depth++;
      else if (ch === '}') depth = Math.max(0, depth - 1);
    }
  }
  return hasFunc && !hasTopLevelExec;
}

const LANG_CANONICAL = {
  python: 'python', python3: 'python', py: 'python', py3: 'python',
  java: 'java', java17: 'java', jdk: 'java',
  c: 'c', c11: 'c', c17: 'c',
  cpp: 'cpp', 'c++': 'cpp', cc: 'cpp', cxx: 'cpp',
  javascript: 'javascript', js: 'javascript', node: 'javascript', nodejs: 'javascript', mjs: 'javascript', cjs: 'javascript',
  typescript: 'typescript', ts: 'typescript', mts: 'typescript',
  csharp: 'csharp', 'c#': 'csharp', cs: 'csharp', dotnet: 'csharp',
  go: 'go', golang: 'go',
  rust: 'rust', rs: 'rust',
  php: 'php', php8: 'php',
  ruby: 'ruby', rb: 'ruby',
  kotlin: 'kotlin', kt: 'kotlin',
  swift: 'swift',
  dart: 'dart',
  r: 'r', rscript: 'r',
  bash: 'bash', sh: 'bash', shell: 'bash',
  sql: 'sql', sqlite: 'sql', sqlite3: 'sql',
};

/**
 * Classifies a code block universally across all supported languages.
 * Returns { isSnippet: boolean, reason: string }.
 */
export function classifyCodeBlock(language, code) {
  const canonical = LANG_CANONICAL[String(language || '').toLowerCase()] || '';
  const src = String(code || '').trim();
  if (!canonical || !src) return { isSnippet: false, reason: '' };
  if (canonical === 'sql') return { isSnippet: false, reason: '' };

  if (canonical === 'python' && isPythonSnippet(src)) {
    return { isSnippet: true, reason: 'Snippet only — add a function call or entry point to run.' };
  }
  if ((canonical === 'javascript' || canonical === 'typescript') && isJsTsSnippet(src)) {
    return { isSnippet: true, reason: 'Snippet only — add a function call to run.' };
  }
  if (canonical === 'ruby' && isRubySnippet(src)) {
    return { isSnippet: true, reason: 'Snippet only — add a method call to run.' };
  }
  if (canonical === 'php' && isPhpSnippet(src)) {
    return { isSnippet: true, reason: 'Snippet only — add a function call to run.' };
  }
  if (canonical === 'bash' && isBashSnippet(src)) {
    return { isSnippet: true, reason: 'Snippet only — invoke the shell function to run.' };
  }
  if (canonical === 'r' && isRSnippet(src)) {
    return { isSnippet: true, reason: 'Snippet only — call the R function to run.' };
  }

  // Compiled / entry-point languages (Java, C, C++, Go, Rust, Kotlin, Dart, C#)
  const cClean = stripCommentsAndStrings(src, 'c');
  if (canonical === 'java' && !/\bstatic\s+void\s+main\s*\(/.test(cClean)) {
    return { isSnippet: true, reason: 'Snippet only — requires a main() entry point to run.' };
  }
  if ((canonical === 'c' || canonical === 'cpp') && !/\b(?:int|void)\s+main\s*\(/.test(cClean)) {
    return { isSnippet: true, reason: 'Snippet only — requires a main() function to run.' };
  }
  if (canonical === 'go' && !/\bfunc\s+main\s*\(/.test(cClean)) {
    return { isSnippet: true, reason: 'Snippet only — requires package main and func main() to run.' };
  }
  if (canonical === 'rust' && !/\bfn\s+main\s*\(/.test(cClean)) {
    return { isSnippet: true, reason: 'Snippet only — requires fn main() to run.' };
  }
  if (canonical === 'kotlin' && !/\bfun\s+main\s*\(/.test(cClean)) {
    return { isSnippet: true, reason: 'Snippet only — requires fun main() to run.' };
  }
  if (canonical === 'dart' && !/\bmain\s*\(/.test(cClean)) {
    return { isSnippet: true, reason: 'Snippet only — requires void main() to run.' };
  }
  if (canonical === 'csharp') {
    const hasMain = /\bstatic\s+(?:async\s+)?(?:void|int|Task(?:<int>)?)\s+Main\s*\(/.test(cClean);
    const hasTypeDecl = /\b(?:class|struct|interface|record|namespace)\s+\w+/.test(cClean);
    if (hasTypeDecl && !hasMain) {
      return { isSnippet: true, reason: 'Snippet only — requires a Main() method to run.' };
    }
  }

  return { isSnippet: false, reason: '' };
}
