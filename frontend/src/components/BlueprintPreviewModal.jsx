import React, { useEffect, useMemo, useState } from 'react';
import {
  Check,
  FileCode2,
  FolderTree,
  Layers,
  Palette,
  Plus,
  ShieldCheck,
  Sparkles,
  Trash2,
  X,
} from 'lucide-react';

const ACCENT_OPTIONS = [
  { id: 'indigo', label: 'Indigo', swatch: '#4f46e5' },
  { id: 'violet', label: 'Violet', swatch: '#7c3aed' },
  { id: 'blue', label: 'Blue', swatch: '#2563eb' },
  { id: 'emerald', label: 'Emerald', swatch: '#059669' },
  { id: 'rose', label: 'Rose', swatch: '#e11d48' },
  { id: 'amber', label: 'Amber', swatch: '#d97706' },
];

const AUTH_OPTIONS = [
  { id: 'auth.login', label: 'Login' },
  { id: 'auth.register', label: 'Register' },
  { id: 'auth.password_hashing', label: 'Password hashing' },
  { id: 'auth.protected_routes', label: 'Protected routes' },
];

export default function BlueprintPreviewModal({
  open,
  promptText,
  blueprint,
  onCancel,
  onApprove,
}) {
  const [notes, setNotes] = useState('');
  const [modules, setModules] = useState([]);
  const [pages, setPages] = useState([]);
  const [authCaps, setAuthCaps] = useState([]);
  const [files, setFiles] = useState([]);
  const [useReactBits, setUseReactBits] = useState(true);
  const [useGluestack, setUseGluestack] = useState(true);
  const [useTailwind, setUseTailwind] = useState(false);
  const [fullRuntimeVerify, setFullRuntimeVerify] = useState(false);
  const [accentColor, setAccentColor] = useState('indigo');
  const [newModule, setNewModule] = useState('');
  const [newPage, setNewPage] = useState('');
  const [newFile, setNewFile] = useState('');

  useEffect(() => {
    if (!open || !blueprint) return;
    setNotes('');
    setModules(Array.isArray(blueprint.modules) ? [...blueprint.modules] : []);
    setPages(Array.isArray(blueprint.pages) ? [...blueprint.pages] : []);
    setAuthCaps(Array.isArray(blueprint.auth_capabilities) ? [...blueprint.auth_capabilities] : []);
    setFiles(
      Array.isArray(blueprint.required_files)
        ? blueprint.required_files.map((f) => (typeof f === 'string' ? f : f.path)).filter(Boolean)
        : []
    );
    setUseReactBits(blueprint.ui_style?.reactbits !== false);
    setUseGluestack(blueprint.ui_style?.gluestack !== false);
    setUseTailwind(Boolean(blueprint.ui_style?.tailwind || blueprint.stack?.use_tailwind));
    setFullRuntimeVerify(false);
    setAccentColor(blueprint.ui_style?.accent_color || 'indigo');
    setNewModule('');
    setNewPage('');
    setNewFile('');
  }, [open, blueprint]);

  const groupedFiles = useMemo(() => {
    const groups = { Backend: [], Frontend: [], Other: [] };
    for (const f of files) {
      if (f.startsWith('backend/')) groups.Backend.push(f);
      else if (f.startsWith('frontend/')) groups.Frontend.push(f);
      else groups.Other.push(f);
    }
    return groups;
  }, [files]);

  if (!open || !blueprint) return null;

  const stack = blueprint.stack || {};
  const toggleAuth = (cap) => {
    setAuthCaps((prev) =>
      prev.includes(cap) ? prev.filter((c) => c !== cap) : [...prev, cap]
    );
  };

  const addItem = (value, setter, list, listSetter) => {
    const clean = value.trim();
    if (!clean) return;
    if (!list.some((item) => item.toLowerCase() === clean.toLowerCase())) {
      listSetter([...list, clean]);
    }
    setter('');
  };

  const handleApprove = () => {
    const accentMeta = ACCENT_OPTIONS.find((a) => a.id === accentColor) || ACCENT_OPTIONS[0];
    const specLines = [
      promptText.trim(),
      '',
      'Approved Blueprint Requirements:',
      modules.length ? `Modules: ${modules.join(', ')}` : null,
      pages.length ? `Pages: ${pages.join(', ')}` : null,
      authCaps.length ? `Auth: ${authCaps.join(', ')}` : null,
      `UI Styling: ${[
        useGluestack ? 'gluestack-ui design tokens/components' : null,
        useReactBits ? 'React Bits animated components (SpotlightCard, AnimatedText, StatCard)' : 'no animations',
        useTailwind ? 'Tailwind CSS' : 'clean CSS custom properties',
        `primary accent color ${accentMeta.label} (${accentMeta.swatch})`,
      ]
        .filter(Boolean)
        .join(', ')}`,
      files.length
        ? `Required files (ensure dedicated backend + frontend files exist for every module above): ${files.join(', ')}`
        : null,
      notes.trim() ? `Additional user edits: ${notes.trim()}` : null,
    ].filter((line) => line !== null);

    onApprove?.(specLines.join('\n'), {
      modules,
      pages,
      auth_capabilities: authCaps,
      ui_style: {
        reactbits: useReactBits,
        gluestack: useGluestack,
        tailwind: useTailwind,
        accent_color: accentColor,
      },
      required_files: files,
      full_runtime_verify: fullRuntimeVerify,
    });
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/60 backdrop-blur-sm p-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby="blueprint-preview-title"
    >
      <div className="w-full max-w-3xl max-h-[90vh] flex flex-col rounded-2xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 shadow-2xl overflow-hidden">
        {/* Header */}
        <div className="flex items-start justify-between gap-3 px-5 py-4 border-b border-slate-200 dark:border-slate-800 bg-gradient-to-r from-indigo-50/90 via-violet-50/70 to-white dark:from-indigo-950/50 dark:via-slate-900 dark:to-slate-900">
          <div className="flex items-center gap-3 min-w-0">
            <div className="h-10 w-10 rounded-xl bg-indigo-600 text-white flex items-center justify-center shrink-0 shadow-md">
              <Layers className="h-5 w-5" />
            </div>
            <div className="min-w-0">
              <h2
                id="blueprint-preview-title"
                className="text-base font-bold text-slate-900 dark:text-slate-100 truncate"
              >
                Project Blueprint Preview
              </h2>
              <p className="text-xs text-slate-600 dark:text-slate-400">
                Review or edit the modules, UI libraries, and files before generation starts.
              </p>
            </div>
          </div>
          <button
            type="button"
            onClick={onCancel}
            aria-label="Close blueprint preview"
            className="rounded-lg p-1.5 text-slate-500 hover:text-slate-800 hover:bg-slate-200/70 dark:text-slate-400 dark:hover:text-slate-100 dark:hover:bg-slate-800 transition-colors"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        {/* Body */}
        <div className="flex-1 overflow-y-auto px-5 py-4 space-y-5">
          {/* Stack badges */}
          <div className="flex flex-wrap items-center gap-2">
            {stack.frontend && (
              <span className="inline-flex items-center gap-1 rounded-full bg-indigo-50 dark:bg-indigo-950/70 border border-indigo-200 dark:border-indigo-800 px-2.5 py-0.5 text-xs font-medium text-indigo-700 dark:text-indigo-300">
                Frontend: {stack.frontend}
              </span>
            )}
            {stack.backend && (
              <span className="inline-flex items-center gap-1 rounded-full bg-emerald-50 dark:bg-emerald-950/70 border border-emerald-200 dark:border-emerald-800 px-2.5 py-0.5 text-xs font-medium text-emerald-700 dark:text-emerald-300">
                Backend: {stack.backend}
              </span>
            )}
            {(stack.databases || []).map((db) => (
              <span
                key={db}
                className="inline-flex items-center gap-1 rounded-full bg-amber-50 dark:bg-amber-950/70 border border-amber-200 dark:border-amber-800 px-2.5 py-0.5 text-xs font-medium text-amber-700 dark:text-amber-300"
              >
                DB: {db}
              </span>
            ))}
          </div>

          {/* UI Libraries & Theme */}
          <section className="rounded-xl border border-slate-200 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-800/40 p-3.5 space-y-3">
            <div className="flex items-center gap-2 text-xs font-semibold uppercase tracking-wide text-slate-700 dark:text-slate-300">
              <Palette className="h-3.5 w-3.5 text-indigo-500" />
              UI Libraries & Theme
            </div>
            <div className="grid grid-cols-1 sm:grid-cols-3 gap-2.5">
              <label className="flex items-start gap-2 rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 p-2.5 cursor-pointer">
                <input
                  type="checkbox"
                  checked={useReactBits}
                  onChange={(e) => setUseReactBits(e.target.checked)}
                  className="mt-0.5 accent-indigo-600"
                />
                <div className="text-xs">
                  <div className="font-semibold text-slate-800 dark:text-slate-100">React Bits</div>
                  <div className="text-slate-500 dark:text-slate-400">Spotlight cards, animated text, hover polish</div>
                </div>
              </label>
              <label className="flex items-start gap-2 rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 p-2.5 cursor-pointer">
                <input
                  type="checkbox"
                  checked={useGluestack}
                  onChange={(e) => setUseGluestack(e.target.checked)}
                  className="mt-0.5 accent-indigo-600"
                />
                <div className="text-xs">
                  <div className="font-semibold text-slate-800 dark:text-slate-100">gluestack-ui</div>
                  <div className="text-slate-500 dark:text-slate-400">Semantic tokens & accessible UI primitives</div>
                </div>
              </label>
              <label className="flex items-start gap-2 rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 p-2.5 cursor-pointer">
                <input
                  type="checkbox"
                  checked={useTailwind}
                  onChange={(e) => setUseTailwind(e.target.checked)}
                  className="mt-0.5 accent-indigo-600"
                />
                <div className="text-xs">
                  <div className="font-semibold text-slate-800 dark:text-slate-100">Tailwind CSS</div>
                  <div className="text-slate-500 dark:text-slate-400">Utility-first responsive styling</div>
                </div>
              </label>
            </div>
            <div className="flex flex-wrap items-center gap-2 pt-1">
              <span className="text-xs font-medium text-slate-600 dark:text-slate-400 mr-1">Accent:</span>
              {ACCENT_OPTIONS.map((opt) => (
                <button
                  key={opt.id}
                  type="button"
                  onClick={() => setAccentColor(opt.id)}
                  className={`inline-flex items-center gap-1.5 rounded-full px-2.5 py-1 text-xs font-medium border transition-colors ${
                    accentColor === opt.id
                      ? 'border-slate-900 dark:border-white bg-slate-900 dark:bg-white text-white dark:text-slate-900'
                      : 'border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 text-slate-700 dark:text-slate-300'
                  }`}
                >
                  <span
                    className="h-2.5 w-2.5 rounded-full"
                    style={{ backgroundColor: opt.swatch }}
                  />
                  {opt.label}
                </button>
              ))}
            </div>
          </section>

          {/* Modules */}
          <section className="space-y-2">
            <div className="flex items-center gap-2 text-xs font-semibold uppercase tracking-wide text-slate-700 dark:text-slate-300">
              <Sparkles className="h-3.5 w-3.5 text-violet-500" />
              Modules ({modules.length})
            </div>
            <div className="flex flex-wrap gap-1.5">
              {modules.map((mod) => (
                <span
                  key={mod}
                  className="inline-flex items-center gap-1.5 rounded-lg border border-violet-200 dark:border-violet-800 bg-violet-50 dark:bg-violet-950/50 px-2.5 py-1 text-xs font-medium text-violet-800 dark:text-violet-200"
                >
                  {mod}
                  <button
                    type="button"
                    onClick={() => setModules((prev) => prev.filter((m) => m !== mod))}
                    className="text-violet-500 hover:text-rose-600"
                    aria-label={`Remove module ${mod}`}
                  >
                    <X className="h-3 w-3" />
                  </button>
                </span>
              ))}
            </div>
            <div className="flex gap-2">
              <input
                type="text"
                value={newModule}
                onChange={(e) => setNewModule(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') {
                    e.preventDefault();
                    addItem(newModule, setNewModule, modules, setModules);
                  }
                }}
                placeholder="Add module (e.g. Reports, Notifications)..."
                className="flex-1 rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 px-3 py-1.5 text-xs text-slate-900 dark:text-slate-100 focus:outline-none focus:ring-2 focus:ring-indigo-500"
              />
              <button
                type="button"
                onClick={() => addItem(newModule, setNewModule, modules, setModules)}
                className="inline-flex items-center gap-1 rounded-lg bg-slate-100 hover:bg-slate-200 dark:bg-slate-800 dark:hover:bg-slate-700 px-3 py-1.5 text-xs font-medium text-slate-800 dark:text-slate-100"
              >
                <Plus className="h-3.5 w-3.5" /> Add
              </button>
            </div>
          </section>

          {/* Pages & Auth */}
          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            <section className="space-y-2">
              <div className="flex items-center gap-2 text-xs font-semibold uppercase tracking-wide text-slate-700 dark:text-slate-300">
                <FolderTree className="h-3.5 w-3.5 text-blue-500" />
                Pages ({pages.length})
              </div>
              <div className="flex flex-wrap gap-1.5">
                {pages.map((pg) => (
                  <span
                    key={pg}
                    className="inline-flex items-center gap-1 rounded-lg border border-blue-200 dark:border-blue-800 bg-blue-50 dark:bg-blue-950/50 px-2 py-0.5 text-xs font-medium text-blue-800 dark:text-blue-200"
                  >
                    {pg}
                    <button
                      type="button"
                      onClick={() => setPages((prev) => prev.filter((p) => p !== pg))}
                      className="text-blue-500 hover:text-rose-600"
                      aria-label={`Remove page ${pg}`}
                    >
                      <X className="h-3 w-3" />
                    </button>
                  </span>
                ))}
              </div>
              <div className="flex gap-2">
                <input
                  type="text"
                  value={newPage}
                  onChange={(e) => setNewPage(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') {
                      e.preventDefault();
                      addItem(newPage, setNewPage, pages, setPages);
                    }
                  }}
                  placeholder="Add page (e.g. profile)..."
                  className="flex-1 rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 px-2.5 py-1.5 text-xs text-slate-900 dark:text-slate-100 focus:outline-none focus:ring-2 focus:ring-indigo-500"
                />
                <button
                  type="button"
                  onClick={() => addItem(newPage, setNewPage, pages, setPages)}
                  className="inline-flex items-center gap-1 rounded-lg bg-slate-100 hover:bg-slate-200 dark:bg-slate-800 dark:hover:bg-slate-700 px-2.5 py-1.5 text-xs font-medium text-slate-800 dark:text-slate-100"
                >
                  <Plus className="h-3.5 w-3.5" />
                </button>
              </div>
            </section>

            <section className="space-y-2">
              <div className="flex items-center gap-2 text-xs font-semibold uppercase tracking-wide text-slate-700 dark:text-slate-300">
                <ShieldCheck className="h-3.5 w-3.5 text-emerald-500" />
                Authentication
              </div>
              <div className="flex flex-wrap gap-1.5">
                {AUTH_OPTIONS.map((opt) => {
                  const active = authCaps.includes(opt.id);
                  return (
                    <button
                      key={opt.id}
                      type="button"
                      onClick={() => toggleAuth(opt.id)}
                      className={`inline-flex items-center gap-1 rounded-lg border px-2.5 py-1 text-xs font-medium transition-colors ${
                        active
                          ? 'border-emerald-300 dark:border-emerald-700 bg-emerald-50 dark:bg-emerald-950/50 text-emerald-800 dark:text-emerald-200'
                          : 'border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 text-slate-500 dark:text-slate-400'
                      }`}
                    >
                      {active && <Check className="h-3 w-3" />}
                      {opt.label}
                    </button>
                  );
                })}
              </div>
            </section>
          </div>

          {/* Planned Files */}
          <section className="space-y-2">
            <div className="flex items-center gap-2 text-xs font-semibold uppercase tracking-wide text-slate-700 dark:text-slate-300">
              <FileCode2 className="h-3.5 w-3.5 text-indigo-500" />
              Planned Files ({files.length})
            </div>
            <div className="max-h-44 overflow-y-auto rounded-xl border border-slate-200 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-950/50 p-3 space-y-2">
              {Object.entries(groupedFiles).map(([groupName, groupList]) =>
                groupList.length ? (
                  <div key={groupName}>
                    <div className="text-[11px] font-semibold text-slate-500 dark:text-slate-400 mb-1">
                      {groupName} ({groupList.length})
                    </div>
                    <div className="grid grid-cols-1 sm:grid-cols-2 gap-1">
                      {groupList.map((fp) => (
                        <div
                          key={fp}
                          className="flex items-center justify-between gap-2 rounded-md bg-white dark:bg-slate-900 border border-slate-200/80 dark:border-slate-800 px-2 py-1 text-[11px] font-mono text-slate-700 dark:text-slate-300"
                        >
                          <span className="truncate">{fp}</span>
                          <button
                            type="button"
                            onClick={() => setFiles((prev) => prev.filter((item) => item !== fp))}
                            className="text-slate-400 hover:text-rose-600 shrink-0"
                            aria-label={`Remove file ${fp}`}
                          >
                            <Trash2 className="h-3 w-3" />
                          </button>
                        </div>
                      ))}
                    </div>
                  </div>
                ) : null
              )}
            </div>
            <div className="flex gap-2">
              <input
                type="text"
                value={newFile}
                onChange={(e) => setNewFile(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') {
                    e.preventDefault();
                    addItem(newFile, setNewFile, files, setFiles);
                  }
                }}
                placeholder="Add file path (e.g. frontend/src/pages/SettingsPage.jsx)..."
                className="flex-1 rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 px-3 py-1.5 text-xs font-mono text-slate-900 dark:text-slate-100 focus:outline-none focus:ring-2 focus:ring-indigo-500"
              />
              <button
                type="button"
                onClick={() => addItem(newFile, setNewFile, files, setFiles)}
                className="inline-flex items-center gap-1 rounded-lg bg-slate-100 hover:bg-slate-200 dark:bg-slate-800 dark:hover:bg-slate-700 px-3 py-1.5 text-xs font-medium text-slate-800 dark:text-slate-100"
              >
                <Plus className="h-3.5 w-3.5" /> Add
              </button>
            </div>
          </section>

          {/* Full Runtime Verify (opt-in) */}
          <label className="flex items-start gap-2.5 rounded-xl border border-amber-200/80 dark:border-amber-800/60 bg-amber-50/50 dark:bg-amber-950/20 p-3 cursor-pointer">
            <input
              type="checkbox"
              checked={fullRuntimeVerify}
              onChange={(e) => setFullRuntimeVerify(e.target.checked)}
              className="mt-0.5 accent-amber-600"
            />
            <div className="text-xs">
              <div className="font-semibold text-slate-800 dark:text-slate-100">
                Full Runtime Verify (Opt-in, slower)
              </div>
              <div className="text-slate-600 dark:text-slate-400">
                Run real Docker dependency install, build, tests, and startup probe during generation (enables outbound network for verification).
              </div>
            </div>
          </label>

          {/* Extra notes */}
          <section className="space-y-1.5">
            <label
              htmlFor="blueprint-notes"
              className="block text-xs font-semibold uppercase tracking-wide text-slate-700 dark:text-slate-300"
            >
              Custom Instructions (Optional)
            </label>
            <textarea
              id="blueprint-notes"
              rows={2}
              value={notes}
              onChange={(e) => setNotes(e.target.value)}
              placeholder="e.g. Use dark glass dashboard theme, add CSV export on tables, seed sample demo records..."
              className="w-full rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 px-3 py-2 text-xs text-slate-900 dark:text-slate-100 focus:outline-none focus:ring-2 focus:ring-indigo-500 resize-none"
            />
          </section>
        </div>

        {/* Footer */}
        <div className="flex items-center justify-end gap-2.5 px-5 py-3.5 border-t border-slate-200 dark:border-slate-800 bg-slate-50/80 dark:bg-slate-900">
          <button
            type="button"
            onClick={onCancel}
            className="rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 hover:bg-slate-100 dark:hover:bg-slate-700 px-4 py-2 text-xs font-semibold text-slate-700 dark:text-slate-200 transition-colors"
          >
            Cancel
          </button>
          <button
            type="button"
            onClick={handleApprove}
            className="inline-flex items-center gap-1.5 rounded-xl bg-gradient-to-r from-indigo-600 to-violet-600 hover:from-indigo-700 hover:to-violet-700 px-4 py-2 text-xs font-semibold text-white shadow-md transition-all"
          >
            <Check className="h-3.5 w-3.5" />
            Approve & Generate Project
          </button>
        </div>
      </div>
    </div>
  );
}
