import { Component, lazy, Suspense, useCallback, useEffect, useRef, useState } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { Loader2, WrapText, Map, AlignLeft, Minus, Plus, Columns2, Rows2, Search, Eye, Code2 } from 'lucide-react';

const LazyEditor = lazy(() =>
  import('@monaco-editor/react').then((mod) => ({ default: mod.Editor || mod.default }))
);
const LazyDiffEditor = lazy(() =>
  import('@monaco-editor/react').then((mod) => ({ default: mod.DiffEditor }))
);

function mapLanguage(lang) {
  const key = (lang || '').toLowerCase();
  const map = {
    python: 'python',
    py: 'python',
    javascript: 'javascript',
    js: 'javascript',
    jsx: 'javascript',
    typescript: 'typescript',
    ts: 'typescript',
    tsx: 'typescript',
    json: 'json',
    html: 'html',
    css: 'css',
    markdown: 'markdown',
    md: 'markdown',
    java: 'java',
    go: 'go',
    rust: 'rust',
    sql: 'sql',
    yaml: 'yaml',
    yml: 'yaml',
    xml: 'xml',
    shell: 'shell',
    bash: 'shell',
    sh: 'shell',
  };
  return map[key] || 'plaintext';
}

class MonacoErrorBoundary extends Component {
  constructor(props) {
    super(props);
    this.state = { hasError: false };
  }
  static getDerivedStateFromError() {
    return { hasError: true };
  }
  render() {
    if (this.state.hasError) {
      return this.props.fallback;
    }
    return this.props.children;
  }
}

export default function MonacoCodeEditor({
  mode = 'code', // 'code' | 'diff'
  value = '',
  original = '',
  modified = '',
  language = 'plaintext',
  readOnly = false,
  revealLine = null, // { line: number, nonce: number }
  sideBySide: sideBySideProp,
  onChange,
  onSave,
}) {
  const [wordWrap, setWordWrap] = useState('on');
  const [minimap, setMinimap] = useState(false);
  const [fontSize, setFontSize] = useState(13);
  const [sideBySide, setSideBySide] = useState(sideBySideProp ?? true);
  const [previewMd, setPreviewMd] = useState(false);
  const [editorRef, setEditorRef] = useState(null);
  const onSaveRef = useRef(onSave);
  useEffect(() => {
    onSaveRef.current = onSave;
  }, [onSave]);
  const [isDark, setIsDark] = useState(
    () => typeof document !== 'undefined' && document.documentElement.classList.contains('dark')
  );

  useEffect(() => {
    if (typeof MutationObserver === 'undefined') return undefined;
    const obs = new MutationObserver(() => {
      setIsDark(document.documentElement.classList.contains('dark'));
    });
    obs.observe(document.documentElement, { attributes: true, attributeFilter: ['class'] });
    return () => obs.disconnect();
  }, []);

  const handleMount = useCallback((editor, monaco) => {
    setEditorRef(editor);
    if (monaco?.KeyMod && monaco?.KeyCode) {
      editor.addCommand(monaco.KeyMod.CtrlCmd | monaco.KeyCode.KeyS, () => {
        onSaveRef.current?.();
      });
    }
  }, []);

  useEffect(() => {
    if (!editorRef || !revealLine?.line || mode !== 'code') return;
    const lineNum = Math.max(1, Number(revealLine.line) || 1);
    try {
      editorRef.revealLineInCenter?.(lineNum);
      editorRef.setPosition?.({ lineNumber: lineNum, column: 1 });
      editorRef.focus?.();
    } catch {
      // ignore if editor is disposed
    }
  }, [editorRef, revealLine, mode]);

  const handleFormat = useCallback(() => {
    editorRef?.getAction?.('editor.action.formatDocument')?.run?.();
  }, [editorRef]);

  const handleFindReplace = useCallback(() => {
    const action = editorRef?.getAction?.(
      readOnly ? 'actions.find' : 'editor.action.startFindReplaceAction'
    );
    action?.run?.();
  }, [editorRef, readOnly]);

  const monacoLang = mapLanguage(language);
  const isMarkdown = mode === 'code' && monacoLang === 'markdown';
  const theme = isDark ? 'vs-dark' : 'vs';

  const fallbackTextarea =
    mode === 'diff' ? (
      <div className="grid grid-cols-1 md:grid-cols-2 h-full bg-slate-950 text-slate-100 font-mono text-xs overflow-auto">
        <pre className="p-3 border-r border-slate-800 whitespace-pre-wrap">{original}</pre>
        <pre className="p-3 whitespace-pre-wrap">{modified}</pre>
      </div>
    ) : (
      <textarea
        value={value}
        readOnly={readOnly}
        onChange={(e) => onChange?.(e.target.value)}
        spellCheck={false}
        className="h-full w-full resize-none bg-slate-950 p-3 font-mono text-xs leading-5 text-slate-100 focus:outline-none"
      />
    );

  return (
    <div className="flex flex-col h-full w-full overflow-hidden">
      <div className="flex items-center justify-end gap-1.5 border-b border-slate-200 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-900/70 px-2.5 py-1 text-[10px] text-slate-500 dark:text-slate-400">
        {isMarkdown && (
          <button
            type="button"
            onClick={() => setPreviewMd((p) => !p)}
            title={previewMd ? 'Switch to Markdown source' : 'Preview rendered Markdown'}
            className={`inline-flex items-center gap-1 rounded px-1.5 py-0.5 hover:bg-slate-200 dark:hover:bg-slate-800 ${
              previewMd ? 'text-violet-600 dark:text-violet-400 font-semibold' : 'text-slate-600 dark:text-slate-300'
            }`}
          >
            {previewMd ? <Code2 className="h-3 w-3" /> : <Eye className="h-3 w-3" />}
            {previewMd ? 'Source' : 'Preview'}
          </button>
        )}
        {mode === 'code' && !previewMd && (
          <button
            type="button"
            onClick={handleFindReplace}
            title={readOnly ? 'Find in file (Ctrl+F)' : 'Find & Replace (Ctrl+H)'}
            className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 hover:bg-slate-200 dark:hover:bg-slate-800"
          >
            <Search className="h-3 w-3" /> {readOnly ? 'Find' : 'Find/Replace'}
          </button>
        )}
        {mode === 'diff' && (
          <button
            type="button"
            onClick={() => setSideBySide((s) => !s)}
            title={sideBySide ? 'Switch to inline diff' : 'Switch to side-by-side diff'}
            className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 hover:bg-slate-200 dark:hover:bg-slate-800 text-slate-600 dark:text-slate-300"
          >
            {sideBySide ? <Rows2 className="h-3 w-3" /> : <Columns2 className="h-3 w-3" />}
            {sideBySide ? 'Inline' : 'Split'}
          </button>
        )}
        <button
          type="button"
          onClick={() => setWordWrap((w) => (w === 'on' ? 'off' : 'on'))}
          title="Toggle word wrap"
          className={`inline-flex items-center gap-1 rounded px-1.5 py-0.5 hover:bg-slate-200 dark:hover:bg-slate-800 ${
            wordWrap === 'on' ? 'text-violet-600 dark:text-violet-400 font-semibold' : ''
          }`}
        >
          <WrapText className="h-3 w-3" /> Wrap
        </button>
        <button
          type="button"
          onClick={() => setMinimap((m) => !m)}
          title="Toggle minimap"
          className={`inline-flex items-center gap-1 rounded px-1.5 py-0.5 hover:bg-slate-200 dark:hover:bg-slate-800 ${
            minimap ? 'text-violet-600 dark:text-violet-400 font-semibold' : ''
          }`}
        >
          <Map className="h-3 w-3" /> Map
        </button>
        {mode === 'code' && !readOnly && (
          <button
            type="button"
            onClick={handleFormat}
            title="Format document"
            className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 hover:bg-slate-200 dark:hover:bg-slate-800"
          >
            <AlignLeft className="h-3 w-3" /> Format
          </button>
        )}
        <div className="inline-flex items-center gap-0.5 rounded border border-slate-200 dark:border-slate-700 px-1">
          <button
            type="button"
            onClick={() => setFontSize((s) => Math.max(11, s - 1))}
            aria-label="Decrease font size"
            className="p-0.5 hover:text-slate-800 dark:hover:text-white"
          >
            <Minus className="h-2.5 w-2.5" />
          </button>
          <span className="px-1 font-mono">{fontSize}</span>
          <button
            type="button"
            onClick={() => setFontSize((s) => Math.min(20, s + 1))}
            aria-label="Increase font size"
            className="p-0.5 hover:text-slate-800 dark:hover:text-white"
          >
            <Plus className="h-2.5 w-2.5" />
          </button>
        </div>
      </div>

      <div className="flex-1 min-h-0">
        {isMarkdown && previewMd ? (
          <div className="h-full overflow-y-auto bg-white dark:bg-slate-950 px-6 py-4 prose prose-sm dark:prose-invert max-w-none">
            <ReactMarkdown remarkPlugins={[remarkGfm]}>{value || ''}</ReactMarkdown>
          </div>
        ) : (
        <MonacoErrorBoundary fallback={fallbackTextarea}>
          <Suspense
            fallback={
              <div className="flex h-full items-center justify-center gap-2 text-xs text-slate-400 bg-slate-950">
                <Loader2 className="h-4 w-4 animate-spin text-violet-400" />
                Loading Monaco editor…
              </div>
            }
          >
            {mode === 'diff' ? (
              <LazyDiffEditor
                height="100%"
                language={monacoLang}
                original={original}
                modified={modified}
                theme={theme}
                keepCurrentOriginalModel
                keepCurrentModifiedModel
                options={{
                  readOnly: true,
                  renderSideBySide: sideBySide,
                  minimap: { enabled: minimap },
                  wordWrap,
                  fontSize,
                  scrollBeyondLastLine: false,
                  automaticLayout: true,
                }}
              />
            ) : (
              <LazyEditor
                height="100%"
                language={monacoLang}
                value={value}
                theme={theme}
                onChange={(val) => onChange?.(val ?? '')}
                onMount={handleMount}
                options={{
                  readOnly,
                  minimap: { enabled: minimap },
                  wordWrap,
                  fontSize,
                  lineNumbers: 'on',
                  scrollBeyondLastLine: false,
                  automaticLayout: true,
                  tabSize: 2,
                  formatOnPaste: true,
                }}
              />
            )}
          </Suspense>
        </MonacoErrorBoundary>
        )}
      </div>
    </div>
  );
}
