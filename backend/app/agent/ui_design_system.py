"""Reusable UI Enhancement Design System (React Bits patterns + gluestack-ui support).

Provides:
1. Lightweight, zero-extra-dependency React Bits-inspired animated/interactive
   component templates (SpotlightCard, AnimatedText, StatCard, GlassNavbar)
   and polished design-token CSS for generated React/Vite/Next.js web projects.
2. Semantic gluestack-ui component & theming guidance activated automatically
   when a prompt requests gluestack-ui, React Native, or Expo.
3. Compact prompt rules injected into ``get_stack_rules(..., "frontend")`` so
   every generated project ships with modern, cohesive, accessible UI out of
   the box without introducing fragile WebGL/peer-dependency failures.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

import httpx

GLUESTACK_DOCS_URL = "https://gluestack.io/ui/docs/components/all-components"
REACTBITS_DOCS_URL = "https://reactbits.dev/get-started/index"
REACTBITS_REGISTRY_URL = "https://reactbits.dev/r/{name}.json"
DEFAULT_REACTBITS_COMPONENTS: tuple[str, ...] = ("SpotlightCard", "BlurText")
_ALLOWED_VARIANTS: frozenset[str] = frozenset({"JS-CSS", "JS-TW", "TS-CSS", "TS-TW"})
_SAFE_COMPONENT_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_REGISTRY_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_REGISTRY_CACHE_TTL_SECONDS = 3600.0

_GLUESTACK_RE = re.compile(
    r"\b(?:gluestack(?:-ui)?|react[\s-]+native|expo|nativewind)\b",
    re.IGNORECASE,
)
_NO_MOTION_RE = re.compile(
    r"\b(?:no\s+animations?|without\s+animations?|plain\s+unstyled|bare\s+html)\b",
    re.IGNORECASE,
)

_ACCENT_HEX_RE = re.compile(
    r"primary\s+accent\s+color\s+[a-zA-Z]+\s*\((#[0-9a-fA-F]{6})\)",
    re.IGNORECASE,
)

# High-confidence Tailwind utility tokens that rarely appear as hand-written plain CSS class names.
_TAILWIND_CLASS_ATTR_RE = re.compile(r"""className\s*=\s*(?:"([^"]+)"|'([^']+)'|\{`([^`]+)`\})""")
_TAILWIND_TOKEN_RE = re.compile(
    r"^(?:"
    r"(?:sm|md|lg|xl|2xl|hover|focus|active|dark):[a-z0-9-]+(?:\/[0-9]+)?|"
    r"(?:flex|inline-flex|grid|hidden|block|inline-block)|"
    r"(?:justify-(?:between|center|end|start|around|evenly))|"
    r"(?:items-(?:center|start|end|stretch|baseline))|"
    r"(?:grid-cols-\d+|col-span-\d+|gap-\d+(?:\.\d+)?)|"
    r"(?:p[xytrbl]?-\d+(?:\.\d+)?|m[xytrbl]?-\d+(?:\.\d+)?|mx-auto|space-[xy]-\d+(?:\.\d+)?)|"
    r"(?:max-w-(?:xs|sm|md|lg|xl|2xl|3xl|4xl|5xl|6xl|7xl|full|screen)|min-h-screen|w-full|h-full)|"
    r"(?:bg-(?:white|black|transparent|(?:slate|gray|zinc|neutral|stone|red|rose|pink|orange|amber|yellow|green|emerald|teal|cyan|sky|blue|indigo|violet|purple)-\d{2,3}(?:\/\d+)?))|"
    r"(?:text-(?:white|black|xs|sm|base|lg|xl|2xl|3xl|4xl|5xl|center|left|right|(?:slate|gray|zinc|neutral|stone|red|rose|pink|orange|amber|yellow|green|emerald|teal|cyan|sky|blue|indigo|violet|purple)-\d{2,3}))|"
    r"(?:font-(?:thin|light|normal|medium|semibold|bold|extrabold))|"
    r"(?:rounded-(?:sm|md|lg|xl|2xl|3xl|full))|"
    r"(?:border-(?:slate|gray|zinc|neutral|red|rose|emerald|blue|indigo|violet|amber)-\d{2,3}|border-[trblxy])|"
    r"(?:shadow-(?:sm|md|lg|xl|2xl|inner|none))|"
    r"(?:tracking-(?:tight|wide|wider|widest)|uppercase|whitespace-nowrap|truncate|animate-spin|backdrop-blur(?:-[a-z]+)?|sticky|top-0|z-\d+|overflow-hidden|transition(?:-[a-z]+)?)"
    r")$"
)
_GENERIC_LAYOUT_TOKENS: frozenset[str] = frozenset({
    "flex", "grid", "hidden", "block", "inline-block", "sticky", "transition", "truncate", "uppercase",
})


def _extract_accent_hex(goal: str = "") -> str | None:
    m = _ACCENT_HEX_RE.search(goal or "")
    return m.group(1).lower() if m else None


def detect_jsx_tailwind_usage(files: dict[str, str]) -> dict[str, list[str]]:
    """Detects JSX/TSX files that use unmistakable Tailwind utility classes.

    Returns ``{path: sorted_sample_tokens}`` only for files containing at least
    3 distinct Tailwind tokens (with at least 2 non-generic tokens like
    ``justify-between``, ``bg-white``, ``text-rose-600``, ``px-8``, ``max-w-4xl``)
    so hand-written plain CSS apps using class names like ``card`` or ``grid``
    never trigger false positives.
    """
    hits: dict[str, list[str]] = {}
    for path, content in (files or {}).items():
        low_path = path.lower().replace("\\", "/")
        if not low_path.endswith((".jsx", ".tsx", ".js", ".ts")):
            continue
        if low_path.startswith("backend/") or "node_modules/" in low_path:
            continue
        found: set[str] = set()
        for m in _TAILWIND_CLASS_ATTR_RE.finditer(content or ""):
            raw = m.group(1) or m.group(2) or m.group(3) or ""
            raw = re.sub(r"\$\{[^}]*\}", " ", raw)
            for tok in raw.split():
                if _TAILWIND_TOKEN_RE.match(tok):
                    found.add(tok)
        specific = [t for t in found if t not in _GENERIC_LAYOUT_TOKENS]
        if len(found) >= 3 and len(specific) >= 2:
            hits[path] = sorted(found)[:12]
    return hits


UI_COMPONENT_BASE_CSS = """
a {
  color: inherit;
  text-decoration: none;
}

input, select, textarea, button {
  font: inherit;
}

input:not([type="checkbox"]):not([type="radio"]),
select,
textarea {
  background: var(--surface);
  color: var(--text);
  border: 1px solid var(--border);
  border-radius: calc(var(--radius) - 2px);
  padding: 0.65rem 0.9rem;
  width: 100%;
  outline: none;
  transition: border-color 0.15s ease, box-shadow 0.15s ease;
}

input:not([type="checkbox"]):not([type="radio"]):focus,
select:focus,
textarea:focus {
  border-color: var(--primary);
  box-shadow: 0 0 0 3px var(--primary-soft);
}

.main-content {
  width: 100%;
  max-width: 1200px;
  margin: 0 auto;
  padding: 2rem 1.5rem 4rem;
}

.hero-section {
  max-width: 760px;
  margin: 4rem auto;
  padding: 3rem 2rem;
  text-align: center;
  border-radius: calc(var(--radius) + 4px);
  background: var(--surface);
  border: 1px solid var(--border);
  box-shadow: var(--shadow-md);
}

.hero-heading {
  font-size: clamp(2rem, 4vw, 3rem);
  font-weight: 800;
  line-height: 1.12;
  letter-spacing: -0.025em;
  margin: 0 0 1rem;
  animation: rbFadeUp 0.5s cubic-bezier(0.22, 1, 0.36, 1) both;
}

.hero-sub {
  font-size: 1.05rem;
  color: var(--text-muted);
  margin: 0 auto 2rem;
  max-width: 540px;
}

.cta-group {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: center;
  gap: 0.85rem;
}

.form-container {
  min-height: calc(100vh - 140px);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 2rem 1rem;
}

.auth-form {
  width: 100%;
  max-width: 420px;
  display: flex;
  flex-direction: column;
  gap: 1rem;
  padding: 2rem;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: calc(var(--radius) + 4px);
  box-shadow: var(--shadow-md);
  animation: rbFadeUp 0.4s cubic-bezier(0.22, 1, 0.36, 1) both;
}

.auth-form h2 {
  font-size: 1.5rem;
  font-weight: 700;
  margin: 0 0 0.25rem;
}

.btn-primary {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 0.45rem;
  padding: 0.65rem 1.25rem;
  border-radius: calc(var(--radius) - 2px);
  border: 1px solid transparent;
  background: var(--primary);
  color: #ffffff;
  font-weight: 600;
  font-size: 0.92rem;
  cursor: pointer;
  transition: background 0.15s ease, transform 0.12s ease, box-shadow 0.15s ease;
}

.btn-primary:hover {
  background: var(--primary-hover, var(--primary));
  box-shadow: var(--shadow-sm);
}

.btn-primary:active {
  transform: scale(0.98);
}

.btn-secondary {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 0.45rem;
  padding: 0.65rem 1.25rem;
  border-radius: calc(var(--radius) - 2px);
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--text);
  font-weight: 600;
  font-size: 0.92rem;
  cursor: pointer;
  transition: border-color 0.15s ease, transform 0.12s ease;
}

.btn-secondary:hover {
  border-color: var(--primary);
}

.rb-stack {
  display: flex;
  flex-direction: column;
  gap: 1rem;
}

.rb-row {
  display: flex;
  align-items: center;
  gap: 0.75rem;
}

.rb-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
  gap: 1.25rem;
}

.rb-badge {
  display: inline-flex;
  align-items: center;
  gap: 0.3rem;
  padding: 0.2rem 0.65rem;
  border-radius: 9999px;
  font-size: 0.75rem;
  font-weight: 600;
  background: var(--primary-soft);
  color: var(--primary);
}

/* gluestack-ui web primitive classes (https://gluestack.io/ui/docs/components/all-components) */
.gs-box { display: block; }
.gs-vstack { display: flex; flex-direction: column; }
.gs-hstack { display: flex; flex-direction: row; align-items: center; }
.gs-center { display: flex; align-items: center; justify-content: center; }
.gs-divider { height: 1px; width: 100%; background: var(--border); border: 0; }
.gs-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 1rem; }
.gs-heading { margin: 0; font-weight: 700; letter-spacing: -0.02em; color: var(--text); }
.gs-text { margin: 0; color: var(--text-muted); font-size: 0.95rem; }
.gs-card { background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius); padding: 1.25rem; box-shadow: var(--shadow-sm); }
.gs-badge { display: inline-flex; align-items: center; gap: 0.3rem; padding: 0.22rem 0.65rem; border-radius: 9999px; font-size: 0.75rem; font-weight: 600; background: var(--primary-soft); color: var(--primary); }
.gs-alert { display: flex; align-items: center; gap: 0.65rem; padding: 0.75rem 1rem; border-radius: 10px; border: 1px solid var(--border); background: var(--surface-muted, var(--surface)); color: var(--text); font-size: 0.9rem; }
.gs-alert-error { border-color: rgba(220, 38, 38, 0.35); background: rgba(220, 38, 38, 0.1); color: var(--danger); }
.gs-alert-success { border-color: rgba(5, 150, 105, 0.35); background: rgba(5, 150, 105, 0.1); color: var(--success); }
.gs-form-control { display: flex; flex-direction: column; gap: 0.35rem; }
.gs-label { font-size: 0.85rem; font-weight: 600; color: var(--text); }
.gs-error-text { font-size: 0.8rem; color: var(--danger); }
.gs-button { display: inline-flex; align-items: center; justify-content: center; gap: 0.45rem; padding: 0.6rem 1.15rem; border-radius: 9px; border: 1px solid transparent; background: var(--primary); color: #ffffff; font-weight: 600; font-size: 0.9rem; cursor: pointer; transition: background 0.15s ease, transform 0.12s ease; }
.gs-button:hover { background: var(--primary-hover, var(--primary)); }
.gs-button:active { transform: scale(0.98); }
.gs-button-outline { background: transparent; color: var(--text); border-color: var(--border); }
.gs-button-outline:hover { border-color: var(--primary); background: var(--primary-soft); }
.gs-button-link { background: transparent; color: var(--primary); padding: 0.25rem 0.5rem; }
.gs-progress { width: 100%; height: 10px; border-radius: 9999px; background: var(--border); overflow: hidden; }
.gs-progress-fill { height: 100%; border-radius: 9999px; background: var(--primary); transition: width 0.3s ease; }
.gs-spinner { display: inline-block; width: 1.25rem; height: 1.25rem; border: 2px solid var(--border); border-top-color: var(--primary); border-radius: 9999px; animation: gsSpin 0.7s linear infinite; }
@keyframes gsSpin { to { transform: rotate(360deg); } }
"""

GLUESTACK_COMPONENTS_JSX = """'use client';

// Web-compatible gluestack-ui primitives following https://gluestack.io/ui/docs/components/all-components
// Zero React Native dependencies — works cleanly in React + Vite + Next.js web builds.
import React from 'react';

const _spaceMap = { xs: '0.25rem', sm: '0.5rem', md: '0.85rem', lg: '1.25rem', xl: '1.75rem', '2xl': '2.25rem' };
const _sizeMap = { xs: '0.75rem', sm: '0.875rem', md: '1rem', lg: '1.25rem', xl: '1.5rem', '2xl': '2rem', '3xl': '2.5rem' };
const _gap = (space) => (space ? _spaceMap[space] || space : undefined);

export function Box({ children, className = '', style = {}, ...props }) {
  return <div className={`gs-box ${className}`.trim()} style={style} {...props}>{children}</div>;
}

export function VStack({ children, space = 'md', className = '', style = {}, ...props }) {
  return <div className={`gs-vstack ${className}`.trim()} style={{ gap: _gap(space), ...style }} {...props}>{children}</div>;
}

export function HStack({ children, space = 'md', className = '', style = {}, ...props }) {
  return <div className={`gs-hstack ${className}`.trim()} style={{ gap: _gap(space), ...style }} {...props}>{children}</div>;
}

export function Center({ children, className = '', style = {}, ...props }) {
  return <div className={`gs-center ${className}`.trim()} style={style} {...props}>{children}</div>;
}

export function Divider({ className = '', style = {}, ...props }) {
  return <hr className={`gs-divider ${className}`.trim()} style={style} {...props} />;
}

export function Grid({ children, className = '', style = {}, ...props }) {
  return <div className={`gs-grid ${className}`.trim()} style={style} {...props}>{children}</div>;
}

export function Heading({ children, size = 'xl', as: Tag = 'h2', className = '', style = {}, ...props }) {
  return <Tag className={`gs-heading ${className}`.trim()} style={{ fontSize: _sizeMap[size] || size, ...style }} {...props}>{children}</Tag>;
}

export function Text({ children, size = 'md', className = '', style = {}, ...props }) {
  return <p className={`gs-text ${className}`.trim()} style={{ fontSize: _sizeMap[size] || size, ...style }} {...props}>{children}</p>;
}

export function Card({ children, className = '', style = {}, ...props }) {
  return <div className={`gs-card ${className}`.trim()} style={style} {...props}>{children}</div>;
}

export function Badge({ children, className = '', style = {}, ...props }) {
  return <span className={`gs-badge ${className}`.trim()} style={style} {...props}>{children}</span>;
}

export function BadgeText({ children, className = '', ...props }) {
  return <span className={className} {...props}>{children}</span>;
}

export function Alert({ children, action = 'info', className = '', style = {}, ...props }) {
  const mod = action === 'error' ? 'gs-alert-error' : action === 'success' ? 'gs-alert-success' : '';
  return <div role="alert" className={`gs-alert ${mod} ${className}`.trim()} style={style} {...props}>{children}</div>;
}

export function AlertText({ children, className = '', ...props }) {
  return <span className={className} {...props}>{children}</span>;
}

export function FormControl({ children, className = '', style = {}, ...props }) {
  return <div className={`gs-form-control ${className}`.trim()} style={style} {...props}>{children}</div>;
}

export function FormControlLabel({ children, htmlFor, className = '', ...props }) {
  return <label htmlFor={htmlFor} className={`gs-label ${className}`.trim()} {...props}>{children}</label>;
}

export function FormControlLabelText({ children, className = '', ...props }) {
  return <span className={className} {...props}>{children}</span>;
}

export function FormControlHelper({ children, className = '', ...props }) {
  return <div className={`gs-helper-text ${className}`.trim()} {...props}>{children}</div>;
}

export function FormControlHelperText({ children, className = '', ...props }) {
  return <span className={className} {...props}>{children}</span>;
}

export function FormControlError({ children, className = '', ...props }) {
  return <div className={`gs-error-text ${className}`.trim()} {...props}>{children}</div>;
}

export function FormControlErrorText({ children, className = '', ...props }) {
  return <span className={className} {...props}>{children}</span>;
}

export function Button({ children, variant = 'solid', onPress, onClick, type = 'button', className = '', ...props }) {
  const mod = variant === 'outline' ? 'gs-button-outline' : variant === 'link' ? 'gs-button-link' : '';
  return (
    <button type={type} onClick={onClick || onPress} className={`gs-button ${mod} ${className}`.trim()} {...props}>
      {children}
    </button>
  );
}

export function ButtonText({ children, className = '', ...props }) {
  return <span className={className} {...props}>{children}</span>;
}

export function Input({ children, className = '', style = {}, ...props }) {
  return <div className={className} style={style} {...props}>{children}</div>;
}

export function InputField({ className = '', onChangeText, onChange, ...props }) {
  const handleChange = (e) => {
    if (onChange) onChange(e);
    if (onChangeText) onChangeText(e.target.value);
  };
  return <input className={`input-field ${className}`.trim()} onChange={handleChange} {...props} />;
}

const _ProgressContext = React.createContext(0);

export function Progress({ value = 0, children, className = '', style = {}, ...props }) {
  const pct = Math.max(0, Math.min(100, Number(value) || 0));
  return (
    <_ProgressContext.Provider value={pct}>
      <div role="progressbar" aria-valuenow={pct} aria-valuemin={0} aria-valuemax={100} className={`gs-progress ${className}`.trim()} style={style} {...props}>
        {children || <div className="gs-progress-fill" style={{ width: `${pct}%` }} />}
      </div>
    </_ProgressContext.Provider>
  );
}

export function ProgressFilledTrack({ className = '', style = {}, ...props }) {
  const pct = React.useContext(_ProgressContext);
  return <div className={`gs-progress-fill ${className}`.trim()} style={{ width: `${pct}%`, ...style }} {...props} />;
}

export function Spinner({ className = '', style = {}, ...props }) {
  return <span role="status" aria-label="Loading" className={`gs-spinner ${className}`.trim()} style={style} {...props} />;
}
"""

UI_DESIGN_TOKENS_CSS = """:root {
  --bg: #f8fafc;
  --surface: #ffffff;
  --surface-muted: #f1f5f9;
  --text: #0f172a;
  --text-muted: #64748b;
  --primary: #4f46e5;
  --primary-hover: #4338ca;
  --primary-soft: rgba(79, 70, 229, 0.12);
  --success: #059669;
  --danger: #dc2626;
  --border: #e2e8f0;
  --radius: 12px;
  --shadow-sm: 0 1px 2px rgba(15, 23, 42, 0.06);
  --shadow-md: 0 8px 24px rgba(15, 23, 42, 0.08);
}

*, *::before, *::after {
  box-sizing: border-box;
}

body {
  margin: 0;
  font-family: Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  background: var(--bg);
  color: var(--text);
  line-height: 1.5;
  -webkit-font-smoothing: antialiased;
}

.rb-fade-in {
  animation: rbFadeUp 0.45s cubic-bezier(0.22, 1, 0.36, 1) both;
}

@keyframes rbFadeUp {
  from {
    opacity: 0;
    transform: translateY(10px);
    filter: blur(4px);
  }
  to {
    opacity: 1;
    transform: translateY(0);
    filter: blur(0);
  }
}

.rb-spotlight-card {
  position: relative;
  overflow: hidden;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 1.25rem;
  box-shadow: var(--shadow-sm);
  transition: transform 0.2s ease, box-shadow 0.2s ease, border-color 0.2s ease;
}

.rb-spotlight-card::before {
  content: "";
  position: absolute;
  inset: 0;
  pointer-events: none;
  opacity: 0;
  background: radial-gradient(
    360px circle at var(--spot-x, 50%) var(--spot-y, 50%),
    var(--primary-soft),
    transparent 65%
  );
  transition: opacity 0.25s ease;
}

.rb-spotlight-card:hover {
  transform: translateY(-2px);
  box-shadow: var(--shadow-md);
  border-color: rgba(79, 70, 229, 0.35);
}

.rb-spotlight-card:hover::before {
  opacity: 1;
}

.rb-glass-nav {
  position: sticky;
  top: 0;
  z-index: 40;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 1rem;
  padding: 0.75rem 1.5rem;
  background: rgba(255, 255, 255, 0.85);
  backdrop-filter: blur(12px);
  border-bottom: 1px solid var(--border);
}

.rb-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 0.45rem;
  padding: 0.6rem 1rem;
  border-radius: 9px;
  border: 1px solid transparent;
  background: var(--primary);
  color: #ffffff;
  font-weight: 600;
  font-size: 0.9rem;
  cursor: pointer;
  transition: background 0.15s ease, transform 0.12s ease;
}

.rb-btn:hover {
  background: var(--primary-hover);
}

.rb-btn:active {
  transform: scale(0.98);
}

.rb-btn:focus-visible {
  outline: 2px solid var(--primary);
  outline-offset: 2px;
}

@media (prefers-reduced-motion: reduce) {
  .rb-fade-in,
  .rb-spotlight-card,
  .rb-spotlight-card::before,
  .rb-btn {
    animation: none;
    transition: none;
  }
}
"""

SPOTLIGHT_CARD_JSX = """'use client';

import React, { useRef } from 'react';

export default function SpotlightCard({ children, className = '', style = {} }) {
  const cardRef = useRef(null);

  const handleMouseMove = (e) => {
    const el = cardRef.current;
    if (!el) return;
    const rect = el.getBoundingClientRect();
    el.style.setProperty('--spot-x', `${e.clientX - rect.left}px`);
    el.style.setProperty('--spot-y', `${e.clientY - rect.top}px`);
  };

  return (
    <div
      ref={cardRef}
      onMouseMove={handleMouseMove}
      className={`rb-spotlight-card ${className}`.trim()}
      style={style}
    >
      {children}
    </div>
  );
}
"""

ANIMATED_TEXT_JSX = """import React from 'react';

export default function AnimatedText({ text, as = 'h1', className = '', delayMs = 0 }) {
  const Tag = as;
  return (
    <Tag
      className={`rb-fade-in ${className}`.trim()}
      style={delayMs ? { animationDelay: `${delayMs}ms` } : undefined}
    >
      {text}
    </Tag>
  );
}
"""

STAT_CARD_JSX = """import React from 'react';
import SpotlightCard from './SpotlightCard';

export default function StatCard({ label, value, subtitle = '', accent = 'var(--primary)' }) {
  return (
    <SpotlightCard>
      <div style={{ fontSize: '0.82rem', fontWeight: 600, color: 'var(--text-muted)', marginBottom: '0.35rem' }}>
        {label}
      </div>
      <div style={{ fontSize: '1.75rem', fontWeight: 700, color: accent, lineHeight: 1.15 }}>
        {value}
      </div>
      {subtitle ? (
        <div style={{ fontSize: '0.8rem', color: 'var(--text-muted)', marginTop: '0.4rem' }}>
          {subtitle}
        </div>
      ) : null}
    </SpotlightCard>
  );
}
"""


def detect_ui_library_preference(goal: str = "", stack: dict[str, Any] | None = None) -> dict[str, bool]:
    """Detects whether a project should use gluestack-ui rules and/or React Bits motion patterns."""
    raw_goal = goal or ""
    fe = str((stack or {}).get("frontend") or "").lower()
    use_gluestack = bool(_GLUESTACK_RE.search(raw_goal)) or fe in ("react-native", "expo")
    use_reactbits = (not _NO_MOTION_RE.search(raw_goal)) and (
        use_gluestack or fe in ("", "react", "react-vite", "nextjs", "vite")
    )
    return {
        "use_gluestack": use_gluestack,
        "use_reactbits_patterns": use_reactbits,
    }


def get_curated_ui_components(frontend_root: str = "frontend") -> dict[str, str]:
    """Returns verified, zero-extra-dependency React Bits-style starter files."""
    prefix = f"{frontend_root.strip('/')}/" if frontend_root.strip("/") else ""
    return {
        f"{prefix}src/components/ui/SpotlightCard.jsx": SPOTLIGHT_CARD_JSX,
        f"{prefix}src/components/ui/AnimatedText.jsx": ANIMATED_TEXT_JSX,
        f"{prefix}src/components/ui/StatCard.jsx": STAT_CARD_JSX,
    }


def build_components_json(use_tailwind: bool = False) -> str:
    """Returns a valid shadcn-compatible components.json wired to the official @react-bits registry."""
    payload = {
        "$schema": "https://ui.shadcn.com/schema.json",
        "style": "default",
        "rsc": False,
        "tsx": False,
        "tailwind": {
            "config": "tailwind.config.js" if use_tailwind else "",
            "css": "src/index.css",
            "baseColor": "slate",
            "cssVariables": True,
        },
        "aliases": {
            "components": "@/components",
            "utils": "@/lib/utils",
        },
        "registries": {
            "@react-bits": REACTBITS_REGISTRY_URL,
        },
    }
    return json.dumps(payload, indent=2) + "\n"


def _merge_npm_dependencies(pkg_json_text: str, deps: list[str]) -> str:
    """Safely merges registry npm dependency specs (e.g. 'motion@^12.23.12') into package.json."""
    if not pkg_json_text or not deps:
        return pkg_json_text
    try:
        pkg = json.loads(pkg_json_text)
    except Exception:
        return pkg_json_text
    if not isinstance(pkg, dict):
        return pkg_json_text
    existing = pkg.setdefault("dependencies", {})
    if not isinstance(existing, dict):
        return pkg_json_text
    changed = False
    for spec in deps:
        raw = str(spec or "").strip()
        if not raw:
            continue
        if raw.startswith("@"):
            # Scoped package like @scope/name@^1.0.0
            at_idx = raw.rfind("@")
            if at_idx > 0:
                name, ver = raw[:at_idx], raw[at_idx + 1 :]
            else:
                name, ver = raw, "latest"
        elif "@" in raw:
            name, ver = raw.split("@", 1)
        else:
            name, ver = raw, "latest"
        name = name.strip()
        ver = ver.strip() or "latest"
        if name and name not in existing:
            existing[name] = ver
            changed = True
    return (json.dumps(pkg, indent=2) + "\n") if changed else pkg_json_text


def fetch_reactbits_component(
    component_name: str,
    *,
    variant: str = "JS-CSS",
    timeout_seconds: float = 8.0,
) -> dict[str, Any] | None:
    """Fetches an official component JSON from https://reactbits.dev/r/{name}-{variant}.json.

    Returns ``None`` on invalid names, network errors, or unexpected payloads so builds
    can fall back gracefully to verified local starter components.
    """
    clean_name = (component_name or "").strip()
    clean_variant = (variant or "JS-CSS").strip().upper()
    if not _SAFE_COMPONENT_NAME_RE.match(clean_name) or clean_variant not in _ALLOWED_VARIANTS:
        return None
    cache_key = f"{clean_name}-{clean_variant}"
    cached = _REGISTRY_CACHE.get(cache_key)
    now = time.monotonic()
    if cached and (now - cached[0]) < _REGISTRY_CACHE_TTL_SECONDS:
        return cached[1]

    url = REACTBITS_REGISTRY_URL.format(name=cache_key)
    try:
        resp = httpx.get(
            url,
            headers={"Accept": "application/json", "User-Agent": "ASCEN-Engine/1.0"},
            timeout=timeout_seconds,
            follow_redirects=True,
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
    except Exception:
        return None

    raw_files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(raw_files, list) or not raw_files:
        return None

    parsed_files: list[dict[str, str]] = []
    for entry in raw_files:
        if not isinstance(entry, dict):
            continue
        raw_path = str(entry.get("path") or "").replace("\\", "/").strip()
        content = entry.get("content")
        if not raw_path or not isinstance(content, str) or not content.strip():
            continue
        filename = raw_path.rsplit("/", 1)[-1]
        if not filename or ".." in filename or "/" in filename:
            continue
        parsed_files.append({"filename": filename, "content": content})

    if not parsed_files:
        return None

    result = {
        "name": clean_name,
        "variant": clean_variant,
        "dependencies": [str(d).strip() for d in (data.get("dependencies") or []) if str(d).strip()],
        "files": parsed_files,
    }
    _REGISTRY_CACHE[cache_key] = (now, result)
    return result


def inject_ui_starter_files(
    files: dict[str, str],
    goal: str = "",
    stack: dict[str, Any] | None = None,
    *,
    fetch_official: bool = False,
    official_components: tuple[str, ...] = DEFAULT_REACTBITS_COMPONENTS,
) -> dict[str, str]:
    """Auto-injects official React Bits registry config/components and design-token CSS into React web builds.

    When ``fetch_official=True``, pulls live component files from ``https://reactbits.dev/r/{name}.json``
    (merging their npm dependencies into ``package.json``) and falls back cleanly to verified local
    starter components if the registry is unreachable. Never overwrites existing LLM-authored files
    and never breaks Tailwind ``@tailwind`` directive ordering.
    """
    if not files:
        return files
    prefs = detect_ui_library_preference(goal, stack)
    if not prefs["use_reactbits_patterns"]:
        return files

    fe_root: str | None = None
    for candidate in ("frontend", ""):
        pkg_key = f"{candidate}/package.json" if candidate else "package.json"
        main_jsx = f"{candidate}/src/main.jsx" if candidate else "src/main.jsx"
        main_tsx = f"{candidate}/src/main.tsx" if candidate else "src/main.tsx"
        if main_jsx in files or main_tsx in files:
            fe_root = candidate
            break
        if pkg_key in files and '"react"' in (files.get(pkg_key) or "").lower():
            fe_root = candidate
            break
    if fe_root is None:
        return files

    out = dict(files)
    prefix = f"{fe_root}/" if fe_root else ""
    pkg_key = f"{prefix}package.json"
    css_key_check = f"{prefix}src/index.css"
    css_raw_check = out.get(css_key_check) or ""
    css_uses_tw = (
        "@tailwind" in css_raw_check.lower()
        or bool(re.search(r"""@import\s+["']tailwindcss(?:/[^"']*)?["']""", css_raw_check, re.IGNORECASE))
    )
    jsx_tw_hits = detect_jsx_tailwind_usage(
        {k: v for k, v in out.items() if (not prefix or k.startswith(prefix))}
    )
    use_tw = bool((stack or {}).get("use_tailwind")) or bool(
        re.search(r"\btailwind\b", goal or "", re.IGNORECASE)
    ) or (
        f"{prefix}tailwind.config.js" in out
        or '"tailwindcss"' in (out.get(pkg_key) or "").lower()
        or css_uses_tw
        or bool(jsx_tw_hits)
    )

    # 1. Always write official components.json so users can run `npx shadcn@latest add @react-bits/...`
    comp_json_key = f"{prefix}components.json"
    if comp_json_key not in out:
        out[comp_json_key] = build_components_json(use_tailwind=use_tw)

    # 1b. If Tailwind is declared/used (package.json, @tailwind in index.css, or Tailwind utility
    # classes in JSX), ensure dependencies, tailwind.config.js, postcss.config.js, and @tailwind
    # directives are ALL present so generated sites never collapse into unstyled HTML.
    if use_tw:
        if pkg_key in out:
            try:
                pkg_obj = json.loads(out[pkg_key])
                if isinstance(pkg_obj, dict):
                    deps_all = {
                        str(k).lower()
                        for k in {
                            **(pkg_obj.get("dependencies") or {}),
                            **(pkg_obj.get("devDependencies") or {}),
                        }
                    }
                    has_tw_vite = "@tailwindcss/vite" in deps_all
                    if not has_tw_vite:
                        dev_deps = pkg_obj.setdefault("devDependencies", {})
                        if isinstance(dev_deps, dict):
                            tw_changed = False
                            for dep_name, dep_ver in (
                                ("tailwindcss", "^3.4.17"),
                                ("postcss", "^8.4.49"),
                                ("autoprefixer", "^10.4.20"),
                            ):
                                if dep_name not in deps_all:
                                    dev_deps[dep_name] = dep_ver
                                    tw_changed = True
                            if tw_changed:
                                out[pkg_key] = json.dumps(pkg_obj, indent=2) + "\n"
            except Exception:
                pass
        has_tw_cfg = any(
            k.startswith(prefix) and k[len(prefix):].startswith("tailwind.config.")
            for k in out
        )
        has_postcss_cfg = any(
            k.startswith(prefix) and k[len(prefix):].startswith("postcss.config.")
            for k in out
        )
        pkg_text = (out.get(pkg_key) or "").lower()
        is_esm = bool(re.search(r'"type"\s*:\s*"module"', pkg_text))
        export_kw = "export default" if is_esm else "module.exports ="
        if not has_tw_cfg:
            out[f"{prefix}tailwind.config.js"] = (
                f"{export_kw} {{\n"
                "  content: ['./index.html', './src/**/*.{js,ts,jsx,tsx}'],\n"
                "  theme: { extend: {} },\n"
                "  plugins: [],\n"
                "};\n"
            )
        if not has_postcss_cfg:
            out[f"{prefix}postcss.config.js"] = (
                f"{export_kw} {{\n"
                "  plugins: {\n"
                "    tailwindcss: {},\n"
                "    autoprefixer: {},\n"
                "  },\n"
                "};\n"
            )

    # 2. Optionally fetch real official React Bits components from reactbits.dev registry
    injected_official_deps: list[str] = []
    if fetch_official:
        variant = "JS-TW" if use_tw else "JS-CSS"
        for comp_name in official_components:
            comp_data = fetch_reactbits_component(comp_name, variant=variant)
            if not comp_data:
                continue
            comp_dir = f"{prefix}src/components/reactbits/{comp_name}"
            for fobj in comp_data["files"]:
                dest = f"{comp_dir}/{fobj['filename']}"
                if dest not in out:
                    out[dest] = fobj["content"]
            injected_official_deps.extend(comp_data["dependencies"])
        if injected_official_deps and pkg_key in out:
            out[pkg_key] = _merge_npm_dependencies(out[pkg_key], injected_official_deps)

    # 3. Ensure verified zero-dep starter components (React Bits + gluestack-ui web primitives) are always present
    for rel_path, body in get_curated_ui_components(fe_root).items():
        if rel_path not in out:
            out[rel_path] = body
    gluestack_key = f"{prefix}src/components/gluestack/index.jsx"
    if gluestack_key not in out:
        out[gluestack_key] = GLUESTACK_COMPONENTS_JSX

    # 4. Ensure design tokens, semantic layout/form styles, and .rb-* micro-interaction classes exist in index.css
    accent_hex = _extract_accent_hex(goal)
    tokens_css = UI_DESIGN_TOKENS_CSS
    if accent_hex:
        tokens_css = tokens_css.replace("--primary: #4f46e5;", f"--primary: {accent_hex};").replace(
            "--primary-hover: #4338ca;", f"--primary-hover: {accent_hex};"
        )
    css_key = f"{prefix}src/index.css"
    if css_key in out:
        existing_css = out[css_key] or ""
        updated_css = existing_css
        if ".rb-spotlight-card" not in updated_css:
            # Strip duplicate :root block when existing CSS already defines custom properties
            snippet = tokens_css
            if ":root" in updated_css:
                marker = "\n*, *::before"
                idx = snippet.find(marker)
                if idx != -1:
                    snippet = snippet[idx:].lstrip()
            updated_css = updated_css.rstrip() + "\n\n/* ASCEN React Bits + gluestack-inspired UI utilities */\n" + snippet
        if ".gs-button" not in updated_css or ".gs-error-text" not in updated_css:
            # Always ensure gluestack-ui web primitive classes exist even if the LLM wrote .hero-section/.auth-form.
            comp_block = UI_COMPONENT_BASE_CSS.strip()
            if ".hero-section" in updated_css or ".auth-form" in updated_css:
                gs_marker = "/* gluestack-ui web primitive classes"
                gs_idx = comp_block.find(gs_marker)
                comp_block = comp_block[gs_idx:].strip() if gs_idx != -1 else comp_block
            # Add semantic layout/form defaults inside @layer components when Tailwind is active
            # so Tailwind utility classes (e.g. bg-white, px-4) always keep higher specificity.
            if "@tailwind" in updated_css.lower() or use_tw:
                comp_block = f"@layer components {{\n{comp_block}\n}}"
            updated_css = updated_css.rstrip() + "\n\n/* ASCEN gluestack-inspired form/layout defaults */\n" + comp_block + "\n"
        # Normalize conflicting @tailwind + @import "tailwindcss/..." ordering so PostCSS never fails
        # with "@import must precede all other statements".
        has_tw_directive = "@tailwind" in updated_css.lower()
        has_tw_import = bool(
            re.search(r"""@import\s+["']tailwindcss(?:/[^"']*)?["']\s*;""", updated_css, re.IGNORECASE)
        )
        if has_tw_directive and has_tw_import:
            updated_css = re.sub(
                r"""^\s*@import\s+["']tailwindcss(?:/[^"']*)?["']\s*;\s*\r?\n?""",
                "",
                updated_css,
                flags=re.IGNORECASE | re.MULTILINE,
            )
        elif use_tw and not has_tw_directive and not has_tw_import:
            updated_css = "@tailwind base;\n@tailwind components;\n@tailwind utilities;\n\n" + updated_css.lstrip()
        out[css_key] = updated_css
    else:
        base_css = tokens_css + "\n" + UI_COMPONENT_BASE_CSS
        if use_tw:
            base_css = "@tailwind base;\n@tailwind components;\n@tailwind utilities;\n\n" + base_css
        out[css_key] = base_css

    # 5. Ensure all injected interactive components carry 'use client'; in Next.js App Router projects.
    try:
        from app.sandbox.universal_verifier import ensure_nextjs_use_client

        out, _ = ensure_nextjs_use_client(out)
    except Exception:
        pass

    return out


def build_ui_enhancement_rules(
    goal: str = "",
    stack: dict[str, Any] | None = None,
    *,
    use_tailwind: bool = False,
) -> str:
    """Returns compact, high-signal UI enhancement rules for generated frontend prompts."""
    prefs = detect_ui_library_preference(goal, stack)
    lines: list[str] = []

    if prefs["use_gluestack"]:
        fe_kind = str((stack or {}).get("frontend") or "").lower()
        is_native = fe_kind in ("react-native", "expo")
        if is_native:
            lines.append(
                "- **gluestack-ui design system:** Use accessible, semantic token-based components "
                "(`Box`, `VStack`, `HStack`, `Heading`, `Text`, `Button`, `Input`, `FormControl`, `Card`, `Badge`, `Modal`) "
                "with `@gluestack-ui/themed` or `gluestack-ui` (consistent `bg`, `surface`, `primary`, `muted`, `danger`, `border` tokens)."
            )
        else:
            lines.append(
                "- **gluestack-ui design system:** On React Native/Expo use `@gluestack-ui/themed` (`Box`, `VStack`, `HStack`, `Heading`, `Text`, `Button`, `Input`, `Card`, `Badge`). "
                "On React/Vite web, do NOT import `@gluestack-ui/themed` (it requires React Native); instead import ONLY from the pre-wired web-compatible exports in `src/components/gluestack/index.jsx` (`Box`, `VStack`, `HStack`, `Center`, `Divider`, `Grid`, `Heading`, `Text`, `Card`, `Badge`, `BadgeText`, `Alert`, `AlertText`, `FormControl`, `FormControlLabel`, `FormControlLabelText`, `FormControlHelper`, `FormControlHelperText`, `FormControlError`, `FormControlErrorText`, `Button`, `ButtonText`, `Input`, `InputField`, `Progress`, `ProgressFilledTrack`, `Spinner` — inspired by "
                f"{GLUESTACK_DOCS_URL}). Do NOT import unlisted gluestack sub-components (such as `ModalBackdrop`, `Toast`, `SelectTrigger`, `SliderTrack`) unless you define and export them in `src/components/gluestack/index.jsx`, "
                "and stick to the single active styling system (Tailwind OR complete plain CSS)."
            )
        lines.append(
            "- Ensure every interactive control has clear accessible labels, focus/pressed states, loading spinners, "
            "and error helper text."
        )
    else:
        style_hint = "Tailwind utility classes" if use_tailwind else "CSS custom properties (`--bg`, `--surface`, `--text`, `--text-muted`, `--primary`, `--border`, `--radius`, `--shadow-sm`)"
        lines.append(
            f"- **gluestack-inspired design tokens:** Define a clean, consistent token palette using {style_hint} "
            "with structured `VStack`/`HStack`/grid spacing, cohesive cards, rounded inputs, primary/secondary buttons, "
            "semantic status badges (success/warning/danger), sticky frosted navbar, and accessible focus rings."
        )

    if prefs["use_reactbits_patterns"]:
        lines.append(
            "- **React Bits-style polish (lightweight, zero extra deps):** ACTUALLY apply and render micro-interactions across pages "
            f"(follow {REACTBITS_DOCS_URL}; import `SpotlightCard`, `AnimatedText`, and `StatCard` from `src/components/ui/` — or fetched official components from `src/components/reactbits/` — inside `HomePage`, `DashboardPage`, `LoginPage`, and `RegisterPage` — do NOT leave them unused). "
            "Use pure CSS transitions/keyframes (cursor-aware spotlight hover glow on cards, smooth fade/blur entrance on hero headings, "
            "subtle hover lift on KPI/stat cards, button press feedback) and ALWAYS include `@media (prefers-reduced-motion: reduce)`."
        )
        lines.append(
            "- **Single consistent theme & complete CSS:** Pick ONE cohesive palette (either light OR dark) across ALL pages and components — NEVER mix a dark `body` with `bg-white text-slate-900` cards. "
            "Style `a` (`color: inherit; text-decoration: none`), `input`, `select`, `textarea`, `table`, `.main-content`, `.hero-section`, `.form-container`, `.auth-form`, and navbar links so zero unstyled browser defaults appear."
        )
        lines.append(
            "- Do NOT install heavy WebGL/Three.js/GSAP packages solely for decorative backgrounds unless the user explicitly requested them."
        )

    return ("\n".join(lines) + "\n") if lines else ""
