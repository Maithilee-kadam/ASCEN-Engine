import { Children, isValidElement, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import rehypeHighlight from 'rehype-highlight';
import {
  AlertCircle,
  Check,
  Code2,
  Copy,
  Download,
  ExternalLink,
  FileArchive,
  FileText,
  Film,
  Folder,
  ImageOff,
  Loader2,
  RefreshCw,
  Sparkles,
  Square,
  Volume2,
} from 'lucide-react';
import { api, buildFileUrl } from '../services/api';
import { normalizeMarkdown } from '../utils/markdownNormalize';
import GeneratedFileCard from './GeneratedFileCard';
import {
  claimAudioPlayback,
  releaseAudioPlayback,
  unlockAudioContext,
} from './audioManager';

function extractPlainText(node) {
  if (node === null || node === undefined || typeof node === 'boolean') return '';
  if (typeof node === 'string' || typeof node === 'number') return String(node);
  if (Array.isArray(node)) return node.map(extractPlainText).join('');
  if (isValidElement(node)) return extractPlainText(node.props?.children);
  return '';
}

function isSafeHref(href) {
  if (!href || typeof href !== 'string') return false;
  const trimmed = href.trim();
  if (trimmed.startsWith('#') || trimmed.startsWith('/')) return true;
  try {
    const parsed = new URL(trimmed, 'https://ascen.local');
    return parsed.protocol === 'http:' || parsed.protocol === 'https:' || parsed.protocol === 'mailto:';
  } catch {
    return false;
  }
}

function CodeBlock({ language, copyText, children }) {
  const [copied, setCopied] = useState(false);

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(copyText);
      setCopied(true);
      setTimeout(() => setCopied(false), 1800);
    } catch {
      // Clipboard API fallback ignored silently
    }
  };

  const label = (language || '').replace(/svgcopy$/i, '').trim() || 'code';

  return (
    <div
      data-testid="code-block"
      className="my-3 overflow-hidden rounded-2xl border border-slate-200 dark:border-slate-700 bg-slate-950 text-slate-100 shadow-sm"
    >
      <div className="flex select-none items-center justify-between border-b border-slate-800 bg-slate-900/90 px-3.5 py-2 text-[11px]">
        <span
          data-testid="code-lang"
          className="font-mono font-medium uppercase tracking-wide text-sky-300"
        >
          {label}
        </span>
        <button
          type="button"
          onClick={handleCopy}
          className="inline-flex items-center gap-1.5 rounded-lg bg-slate-800 hover:bg-slate-700 px-2.5 py-1 font-medium text-slate-200 transition-colors"
          aria-label="Copy code"
        >
          {copied ? (
            <Check aria-hidden="true" className="h-3 w-3 text-emerald-400" />
          ) : (
            <Copy aria-hidden="true" className="h-3 w-3" />
          )}
          <span>{copied ? 'Copied' : 'Copy'}</span>
        </button>
      </div>
      <pre className="m-0 overflow-x-auto bg-transparent p-3.5 text-xs leading-relaxed font-mono text-slate-100">
        {children}
      </pre>
    </div>
  );
}

const REMARK_PLUGINS = [remarkGfm];
const REHYPE_PLUGINS = [[rehypeHighlight, { detect: false, ignoreMissing: true }]];

const MARKDOWN_COMPONENTS = {
  h1: ({ children }) => (
    <h1 className="mt-4 mb-2 text-lg font-bold tracking-tight text-slate-900 dark:text-white first:mt-0">
      {children}
    </h1>
  ),
  h2: ({ children }) => (
    <h2 className="mt-3.5 mb-2 text-base font-bold tracking-tight text-slate-900 dark:text-white first:mt-0">
      {children}
    </h2>
  ),
  h3: ({ children }) => (
    <h3 className="mt-3 mb-1.5 text-sm font-semibold text-slate-900 dark:text-slate-100 first:mt-0">
      {children}
    </h3>
  ),
  h4: ({ children }) => (
    <h4 className="mt-2.5 mb-1 text-sm font-semibold text-slate-800 dark:text-slate-200 first:mt-0">
      {children}
    </h4>
  ),
  p: ({ children }) => <p className="my-2 leading-relaxed first:mt-0 last:mb-0">{children}</p>,
  strong: ({ children }) => (
    <strong className="font-semibold text-slate-900 dark:text-white">{children}</strong>
  ),
  em: ({ children }) => <em className="italic">{children}</em>,
  ul: ({ children }) => (
    <ul className="my-2 list-disc space-y-1 pl-5 marker:text-blue-500 dark:marker:text-violet-400">
      {children}
    </ul>
  ),
  ol: ({ children }) => (
    <ol className="my-2 list-decimal space-y-1 pl-5 marker:font-medium marker:text-blue-600 dark:marker:text-violet-400">
      {children}
    </ol>
  ),
  li: ({ children }) => <li className="leading-relaxed">{children}</li>,
  blockquote: ({ children }) => (
    <blockquote className="my-2.5 rounded-r-xl border-l-4 border-violet-400 dark:border-violet-500 bg-slate-50 dark:bg-slate-800/50 px-3.5 py-2 text-slate-700 dark:text-slate-300 italic">
      {children}
    </blockquote>
  ),
  hr: () => <hr className="my-3 border-slate-200 dark:border-slate-700" />,
  a: ({ href, children }) => {
    if (!isSafeHref(href)) {
      return <span>{children}</span>;
    }
    return (
      <a
        href={href}
        target="_blank"
        rel="noopener noreferrer"
        className="font-medium text-blue-600 dark:text-sky-400 underline decoration-blue-300 dark:decoration-sky-700 underline-offset-2 hover:text-violet-600 dark:hover:text-violet-300"
      >
        {children}
      </a>
    );
  },
  table: ({ children }) => (
    <div className="my-3 overflow-x-auto rounded-xl border border-slate-200 dark:border-slate-700">
      <table className="min-w-full divide-y divide-slate-200 dark:divide-slate-700 text-xs">
        {children}
      </table>
    </div>
  ),
  thead: ({ children }) => (
    <thead className="bg-slate-50 dark:bg-slate-800/80 text-left font-semibold text-slate-700 dark:text-slate-200">
      {children}
    </thead>
  ),
  tbody: ({ children }) => (
    <tbody className="divide-y divide-slate-100 dark:divide-slate-800 bg-white dark:bg-slate-900">
      {children}
    </tbody>
  ),
  tr: ({ children }) => <tr>{children}</tr>,
  th: ({ children }) => <th className="px-3 py-2 font-semibold whitespace-nowrap">{children}</th>,
  td: ({ children }) => <td className="px-3 py-2 align-top text-slate-700 dark:text-slate-300">{children}</td>,
  pre: ({ children }) => {
    const childArray = Children.toArray(children);
    const codeEl = childArray.find((c) => isValidElement(c));
    const className = (codeEl && isValidElement(codeEl) ? codeEl.props?.className : '') || '';
    const langMatch = String(className).match(/language-([a-zA-Z0-9_+#.-]+)/i);
    const language = langMatch ? langMatch[1] : '';
    const codeChildren = codeEl && isValidElement(codeEl) ? codeEl.props?.children : children;
    const copyText = extractPlainText(codeChildren).replace(/\n$/, '');

    return (
      <CodeBlock language={language} copyText={copyText}>
        <code className={`hljs bg-transparent p-0 font-mono text-xs leading-relaxed text-slate-100 ${className}`}>
          {codeChildren}
        </code>
      </CodeBlock>
    );
  },
  code: ({ className, children, ...props }) => {
    const isBlock = typeof className === 'string' && /(?:language-|hljs)/.test(className);
    if (isBlock) {
      return (
        <code className={className} {...props}>
          {children}
        </code>
      );
    }
    return (
      <code
        className="rounded-md bg-slate-100 dark:bg-slate-800 px-1.5 py-0.5 font-mono text-[12px] text-violet-700 dark:text-sky-300"
        {...props}
      >
        {children}
      </code>
    );
  },
};

function RichMessageContent({ content }) {
  const normalized = useMemo(() => normalizeMarkdown(content), [content]);

  return (
    <div className="ascen-markdown text-sm text-slate-800 dark:text-slate-100 break-words">
      <ReactMarkdown
        remarkPlugins={REMARK_PLUGINS}
        rehypePlugins={REHYPE_PLUGINS}
        components={MARKDOWN_COMPONENTS}
      >
        {normalized}
      </ReactMarkdown>
    </div>
  );
}

function isLeakedToolJson(text) {
  if (!text || typeof text !== 'string') return false;
  const trimmed = text.trim();
  if (!trimmed.startsWith('{') && !trimmed.startsWith('```json')) return false;
  return /"(?:action|tool_name|tool)"\s*:/.test(trimmed) && (/"action_input"\s*:/.test(trimmed) || /dalle\.text2im|text2im|image_gen/i.test(trimmed));
}

function ImageArtifactCard({ art }) {
  const [loaded, setLoaded] = useState(false);
  const [failed, setFailed] = useState(false);
  const [retryKey, setRetryKey] = useState(0);

  const rawPreview = art.preview_url || art.url;
  const rawDownload = art.download_url || art.url;
  const filename = art.filename || art.name || 'generated-image.png';
  const previewSrc = rawPreview
    ? `${buildFileUrl(rawPreview)}${retryKey ? `&r=${retryKey}` : ''}`
    : '';
  const rawDownloadWithToken = rawDownload ? buildFileUrl(rawDownload) : '';
  const downloadHref = rawDownloadWithToken
    ? `${rawDownloadWithToken}${rawDownloadWithToken.includes('?') ? '&' : '?'}download=1`
    : '';
  const meta = art.metadata || {};
  const dimLabel =
    meta.width && meta.height
      ? `${meta.width}×${meta.height}${meta.format ? ` · ${meta.format}` : ''}`
      : '';

  if (art.status === 'failed' || !rawPreview) {
    return (
      <div className="flex items-start gap-2.5 rounded-2xl border border-amber-200 dark:border-amber-800/60 bg-amber-50 dark:bg-amber-950/30 px-4 py-3 text-xs text-amber-900 dark:text-amber-200 max-w-md">
        <ImageOff className="h-4 w-4 shrink-0 mt-0.5 text-amber-600 dark:text-amber-400" />
        <span>{art.error || 'Image generation failed. Please try again.'}</span>
      </div>
    );
  }

  return (
    <div className="overflow-hidden rounded-2xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 shadow-card max-w-md">
      <div className="relative bg-slate-50 dark:bg-slate-950 min-h-[160px] flex items-center justify-center">
        {!loaded && !failed && (
          <div className="absolute inset-0 flex items-center justify-center gap-2 text-xs text-slate-400">
            <Loader2 className="h-4 w-4 animate-spin text-blue-500" />
            <span>Loading image...</span>
          </div>
        )}
        {failed ? (
          <div className="p-6 text-center space-y-2 text-xs text-slate-500 dark:text-slate-400">
            <ImageOff className="h-6 w-6 mx-auto text-slate-400" />
            <p>This image preview could not be loaded or has expired.</p>
            <button
              type="button"
              onClick={() => {
                setFailed(false);
                setLoaded(false);
                setRetryKey((k) => k + 1);
              }}
              className="inline-flex items-center gap-1 rounded-lg border border-slate-200 dark:border-slate-700 px-2.5 py-1 text-xs font-medium text-blue-600 dark:text-sky-300 hover:bg-slate-100 dark:hover:bg-slate-800"
            >
              <RefreshCw className="h-3 w-3" />
              Retry preview
            </button>
          </div>
        ) : (
          <img
            key={retryKey}
            src={previewSrc}
            alt={filename}
            onLoad={() => setLoaded(true)}
            onError={() => setFailed(true)}
            className={`w-full h-auto object-cover transition-opacity duration-200 ${
              loaded ? 'opacity-100' : 'opacity-0'
            }`}
          />
        )}
      </div>
      <div className="flex items-center justify-between gap-2 px-3.5 py-2.5 text-xs text-slate-500 dark:text-slate-400 border-t border-slate-100 dark:border-slate-800">
        <div className="min-w-0">
          <div className="truncate font-medium text-slate-700 dark:text-slate-200">{filename}</div>
          {dimLabel && <div className="text-[11px] text-slate-400">{dimLabel}</div>}
        </div>
        <a
          href={downloadHref}
          download={filename}
          className="inline-flex shrink-0 items-center gap-1.5 rounded-lg bg-sky-50 dark:bg-slate-800 border border-sky-200 dark:border-slate-700 px-2.5 py-1.5 font-medium text-blue-700 dark:text-sky-300 hover:bg-sky-100 dark:hover:bg-slate-700 transition-colors"
        >
          <Download className="h-3.5 w-3.5" />
          Download
        </a>
      </div>
    </div>
  );
}

export default function MessageBubble({ message }) {
  const isUser = message.role === 'user';
  const [previewHtml, setPreviewHtml] = useState(null);
  const [ttsState, setTtsState] = useState('idle'); // idle | loading | playing
  const [ttsError, setTtsError] = useState('');
  const audioRef = useRef(null);
  const audioSourceRef = useRef(null);
  const audioUrlRef = useRef(null);
  const cachedAudioRef = useRef(null); // { text, blob }
  const ttsAbortRef = useRef(null);
  const ownerIdRef = useRef(message.id || `msg-${Math.random().toString(36).slice(2)}`);

  const stopPlayback = useCallback((clearError = false) => {
    if (ttsAbortRef.current) {
      ttsAbortRef.current.abort();
      ttsAbortRef.current = null;
    }
    if (audioSourceRef.current) {
      const srcNode = audioSourceRef.current;
      audioSourceRef.current = null;
      srcNode.onended = null;
      try {
        srcNode.stop(0);
      } catch {
        // node may already have stopped
      }
      try {
        srcNode.disconnect();
      } catch {
        // ignore
      }
    }
    if (audioRef.current) {
      const oldAudio = audioRef.current;
      audioRef.current = null;
      // Detach event handlers FIRST so releasing the media buffer never triggers a false error
      oldAudio.onended = null;
      oldAudio.onerror = null;
      oldAudio.oncanplay = null;
      try {
        oldAudio.pause();
        oldAudio.currentTime = 0;
        oldAudio.removeAttribute('src');
        oldAudio.load();
      } catch {
        // ignore cleanup errors
      }
    }
    if (audioUrlRef.current) {
      URL.revokeObjectURL(audioUrlRef.current);
      audioUrlRef.current = null;
    }
    releaseAudioPlayback(ownerIdRef.current);
    setTtsState('idle');
    if (clearError) {
      setTtsError('');
    }
  }, []);

  useEffect(() => {
    return () => {
      stopPlayback(false);
      cachedAudioRef.current = null;
    };
  }, [stopPlayback]);

  const playAudioBlob = useCallback(
    async (blob, audioCtx) => {
      const typedBlob =
        blob.type && blob.type.startsWith('audio/')
          ? blob
          : new Blob([blob], { type: 'audio/wav' });

      // Primary path: Web Audio API (avoids Chrome autoplay expiration after >5s fetch
      // and eliminates HTMLAudioElement empty-src error events)
      if (audioCtx) {
        try {
          if (audioCtx.state === 'suspended') {
            await audioCtx.resume();
          }
          const arrayBuf = await typedBlob.arrayBuffer();
          const decoded = await audioCtx.decodeAudioData(arrayBuf.slice(0));
          const source = audioCtx.createBufferSource();
          source.buffer = decoded;
          source.connect(audioCtx.destination);
          audioSourceRef.current = source;
          source.onended = () => {
            if (audioSourceRef.current === source) {
              stopPlayback(false);
            }
          };
          source.start(0);
          setTtsState('playing');
          return;
        } catch {
          // Fall back gracefully to HTMLAudioElement below
          if (audioSourceRef.current) {
            try {
              audioSourceRef.current.disconnect();
            } catch {
              // ignore
            }
            audioSourceRef.current = null;
          }
        }
      }

      // Fallback path: HTMLAudioElement
      const url = URL.createObjectURL(typedBlob);
      audioUrlRef.current = url;
      const audio = new Audio(url);
      audio.preload = 'auto';
      audioRef.current = audio;

      audio.onended = () => {
        if (audioRef.current === audio) {
          stopPlayback(false);
        }
      };
      audio.onerror = () => {
        if (audioRef.current !== audio) return;
        const code = audio.error?.code;
        stopPlayback(false);
        setTtsError(
          code === 4
            ? 'This audio format could not be decoded by your browser.'
            : 'Could not play the generated audio.'
        );
      };

      await audio.play();
      if (audioRef.current === audio) {
        setTtsState('playing');
      }
    },
    [stopPlayback]
  );

  const handleToggleSpeak = async (text) => {
    setTtsError('');
    if (!text || !text.trim()) {
      setTtsError('Nothing to read aloud.');
      return;
    }
    if (ttsState === 'playing' || ttsState === 'loading') {
      stopPlayback(true);
      return;
    }

    // Unlock audio output synchronously inside this user gesture BEFORE any await!
    const audioCtx = unlockAudioContext();

    // Ensure no overlapping playback from any other message bubble
    claimAudioPlayback(ownerIdRef.current, () => stopPlayback(false));

    // Replay instantly from local cache if this exact message was already synthesized
    if (cachedAudioRef.current && cachedAudioRef.current.text === text) {
      try {
        await playAudioBlob(cachedAudioRef.current.blob, audioCtx);
        return;
      } catch {
        // If replay fails unexpectedly, clear cache and regenerate once
        cachedAudioRef.current = null;
      }
    }

    setTtsState('loading');
    const controller = new AbortController();
    ttsAbortRef.current = controller;
    try {
      const blob = await api.synthesizeSpeech(text, { signal: controller.signal });
      if (ttsAbortRef.current !== controller) return;
      ttsAbortRef.current = null;

      cachedAudioRef.current = { text, blob };
      await playAudioBlob(blob, audioCtx);
    } catch (err) {
      if (err?.name === 'AbortError') {
        stopPlayback(false);
        return;
      }
      stopPlayback(false);
      setTtsError(err?.message || 'Voice playback failed. Please try again.');
    } finally {
      if (ttsAbortRef.current === controller) {
        ttsAbortRef.current = null;
      }
    }
  };

  if (isUser) {
    return (
      <div className="flex justify-end">
        <div className="max-w-[85%] sm:max-w-[75%] space-y-2">
          <div className="rounded-3xl rounded-br-lg ascen-gradient px-5 py-3.5 text-sm leading-relaxed text-white shadow-soft whitespace-pre-wrap">
            {message.content}
          </div>
          {message.attachments?.length > 0 && (
            <div className="flex flex-wrap justify-end gap-1.5">
              {message.attachments.map((att) => {
                const isFolder = att.type === 'workspace_folder';
                const count = att.file_count;
                return (
                  <a
                    key={att.file_id || att.workspace_id || att.name}
                    href={buildFileUrl(att.url)}
                    target="_blank"
                    rel="noreferrer"
                    className={`inline-flex items-center gap-1.5 rounded-xl border px-2.5 py-1 text-xs hover:underline ${
                      isFolder
                        ? 'bg-violet-50 dark:bg-slate-800 border-violet-200 dark:border-violet-700/60 text-violet-700 dark:text-violet-300'
                        : 'bg-sky-50 dark:bg-slate-800 border-sky-200 dark:border-slate-700 text-blue-700 dark:text-sky-300'
                    }`}
                  >
                    {isFolder ? (
                      <Folder className="h-3 w-3 shrink-0" />
                    ) : (
                      <FileText className="h-3 w-3 shrink-0" />
                    )}
                    <span className="max-w-[160px] truncate">{att.name}</span>
                    {isFolder && typeof count === 'number' && (
                      <span className="opacity-75">
                        · {count} {count === 1 ? 'file' : 'files'}
                      </span>
                    )}
                  </a>
                );
              })}
            </div>
          )}
        </div>
      </div>
    );
  }

  if (message.status === 'failed' || message.status === 'cancelled') {
    return (
      <div className="flex justify-start">
        <div className="max-w-[90%] sm:max-w-[80%] flex items-start gap-3 rounded-2xl border border-amber-200 dark:border-amber-800/60 bg-amber-50 dark:bg-amber-950/30 px-4 py-3 text-sm text-amber-900 dark:text-amber-200">
          <AlertCircle className="h-4 w-4 shrink-0 mt-0.5 text-amber-600 dark:text-amber-400" />
          <div>
            <div className="font-medium mb-0.5">
              {message.status === 'cancelled' ? 'Task stopped' : 'Unable to complete request'}
            </div>
            <p className="text-xs leading-relaxed opacity-90">
              {message.error_message || 'Please try again in a moment.'}
            </p>
          </div>
        </div>
      </div>
    );
  }

  // Deduplicate file & image artifacts by file_id to prevent duplicate rendering
  const seenFileIds = new Set();
  const artifacts = (message.artifacts || []).filter((art) => {
    if (
      art?.file_id &&
      (art.type === 'image' || art.type === 'generated_file' || art.type === 'project_bundle' || art.type === 'file')
    ) {
      if (seenFileIds.has(art.file_id)) return false;
      seenFileIds.add(art.file_id);
    }
    return true;
  });

  const hasImageArtifact = artifacts.some((art) => art?.type === 'image');
  const displayContent = isLeakedToolJson(message.content)
    ? hasImageArtifact
      ? ''
      : 'Unable to execute that internal action directly. Please rephrase your request.'
    : message.content;

  return (
    <div className="flex justify-start gap-3">
      <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-xl ascen-gradient-soft border border-blue-200/70 dark:border-violet-500/30 text-violet-600 dark:text-violet-300 mt-1">
        <Sparkles className="h-4 w-4" />
      </div>

      <div className="max-w-[88%] sm:max-w-[78%] space-y-3">
        {displayContent && (
          <div className="rounded-3xl rounded-tl-lg border border-slate-200/80 dark:border-slate-800 bg-white dark:bg-slate-900 px-5 py-3.5 text-sm leading-relaxed text-slate-800 dark:text-slate-100 shadow-card">
            <RichMessageContent content={displayContent} />
          </div>
        )}

        {/* Artifacts: Generated Files, Images, Project Bundles & Interactive HTML Previews */}
        {artifacts.length > 0 && (
          <div className="space-y-2.5">
            {artifacts.map((art, idx) => {
              if (art.type === 'generated_file') {
                return <GeneratedFileCard key={art.file_id || `genfile-${idx}`} artifact={art} />;
              }

              if (art.type === 'image') {
                return <ImageArtifactCard key={art.file_id || `img-${idx}`} art={art} />;
              }

              if (art.type === 'video_analysis') {
                const unavailable = art.status === 'media_tools_unavailable';
                return (
                  <div
                    key={art.file_id || `vid-${idx}`}
                    className={`rounded-2xl border p-3.5 text-xs space-y-2 max-w-xl ${
                      unavailable
                        ? 'border-amber-200 dark:border-amber-800/60 bg-amber-50/70 dark:bg-amber-950/30 text-amber-900 dark:text-amber-200'
                        : 'border-sky-200 dark:border-sky-800/60 bg-sky-50/50 dark:bg-slate-900 text-slate-800 dark:text-slate-100'
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <div className="flex items-center gap-2 font-semibold">
                        <Film className="h-4 w-4 shrink-0" />
                        <span className="truncate">{art.filename || 'Video'}</span>
                      </div>
                      <span className="rounded-md bg-white/80 dark:bg-slate-800 px-2 py-0.5 text-[10px] font-semibold uppercase">
                        {unavailable ? 'ffmpeg unavailable' : `${art.frames_analyzed || 0} frames`}
                      </span>
                    </div>
                    {art.limitation && <div className="text-[11px]">{art.limitation}</div>}
                    {art.timestamps?.length > 0 && (
                      <div className="flex flex-wrap gap-1">
                        {art.timestamps.map((ts) => (
                          <span key={ts} className="rounded bg-white/80 dark:bg-slate-800 px-1.5 py-0.5 font-mono text-[10px]">
                            {ts}
                          </span>
                        ))}
                      </div>
                    )}
                    {art.transcript && (
                      <details className="text-[11px]">
                        <summary className="cursor-pointer font-medium">Audio transcript</summary>
                        <pre className="mt-1 whitespace-pre-wrap text-[10px] opacity-90">{art.transcript}</pre>
                      </details>
                    )}
                  </div>
                );
              }

              if (art.type === 'project_bundle' || art.type === 'file') {
                const dlUrl = art.download_url || art.url;
                const dlWithToken = dlUrl ? buildFileUrl(dlUrl) : '';
                const href = dlWithToken
                  ? `${dlWithToken}${dlWithToken.includes('?') ? '&' : '?'}download=1`
                  : '';
                const checks = art.verification?.checks || [];
                const stages = art.verification?.stages || null;
                const overallStatus = art.verification?.overall_status || null;
                const profile = art.verification?.profile || null;
                const notExecReasons = art.verification?.not_executed_reasons || [];
                const lc = art.verification?.lifecycle || null;
                const execLogs = art.verification?.execution_logs || [];
                const stateBadge = (val) => {
                  if (val === true || val === 'passed' || val === 'PASSED') {
                    return 'bg-emerald-50 text-emerald-700 dark:bg-emerald-950/50 dark:text-emerald-300 border-emerald-200/70 dark:border-emerald-800/60';
                  }
                  if (val === false || val === 'failed' || val === 'FAILED') {
                    return 'bg-rose-50 text-rose-700 dark:bg-rose-950/50 dark:text-rose-300 border-rose-200/70 dark:border-rose-800/60';
                  }
                  if (val === 'NOT APPLICABLE') {
                    return 'bg-slate-50 text-slate-500 dark:bg-slate-800 dark:text-slate-400 border-slate-200/70 dark:border-slate-700';
                  }
                  return 'bg-amber-50 text-amber-700 dark:bg-amber-950/50 dark:text-amber-300 border-amber-200/70 dark:border-amber-800/60';
                };
                const stateLabel = (val) => {
                  if (val === 'PASSED' || val === 'FAILED' || val === 'NOT EXECUTED' || val === 'NOT APPLICABLE') {
                    return val;
                  }
                  if (val === true || val === 'passed') return 'PASSED';
                  if (val === false || val === 'failed') return 'FAILED';
                  if (val === 'skipped_no_sandbox') return 'NOT EXECUTED';
                  if (val === 'skipped_no_tests') return 'NOT APPLICABLE';
                  return 'NOT EXECUTED';
                };
                const stageEntries = stages
                  ? [
                      ['Generated', stages.generated],
                      ['Static', stages.static],
                      ['Dependencies', stages.dependencies],
                      ['Build', stages.build],
                      ['Tests', stages.tests],
                      ['Runtime', stages.runtime],
                    ]
                  : lc
                  ? [
                      ['Generated', lc.generated],
                      ['Static', lc.static_verified],
                      ['Build', lc.built],
                      ['Tests', lc.tested],
                      ['Runtime', lc.running],
                    ]
                  : [];
                return (
                  <div
                    key={art.file_id || `bundle-${idx}`}
                    className="rounded-2xl border border-blue-200 dark:border-violet-800/50 bg-sky-50/40 dark:bg-slate-900 p-4 space-y-3 max-w-xl"
                  >
                    <div className="flex items-start justify-between gap-3">
                      <div className="flex items-center gap-2.5 min-w-0">
                        <FileArchive className="h-5 w-5 shrink-0 text-violet-600 dark:text-violet-400" />
                        <div className="min-w-0">
                          <div className="truncate text-sm font-semibold text-slate-900 dark:text-white">
                            {art.filename || art.name || 'project.zip'}
                          </div>
                          <div className="flex flex-wrap items-center gap-1.5 text-[11px] text-slate-500 dark:text-slate-400">
                            {art.file_count ? <span>{art.file_count} files</span> : null}
                            {art.size_bytes ? <span>· {Math.round(art.size_bytes / 1024)} KB</span> : null}
                            {overallStatus && (
                              <span className={`rounded-md border px-1.5 py-0.5 text-[10px] font-semibold ${stateBadge(overallStatus === 'FULLY VERIFIED' ? 'PASSED' : overallStatus === 'FAILED' ? 'FAILED' : 'NOT EXECUTED')}`}>
                                {overallStatus}
                              </span>
                            )}
                          </div>
                          {profile?.languages?.length > 0 && (
                            <div className="mt-0.5 text-[10px] text-slate-400">
                              {profile.architecture} · {profile.languages.join(', ')}
                            </div>
                          )}
                        </div>
                      </div>
                      {href && (
                        <a
                          href={href}
                          download={art.filename || art.name || 'project.zip'}
                          className="inline-flex shrink-0 items-center gap-1.5 rounded-xl ascen-gradient px-3 py-1.5 text-xs font-semibold text-white shadow-soft"
                        >
                          <Download className="h-3.5 w-3.5" />
                          Download ZIP
                        </a>
                      )}
                    </div>
                    {stageEntries.length > 0 && (
                      <div className="flex flex-wrap gap-1.5 text-[10px] font-medium">
                        {stageEntries.map(([label, val]) => (
                          <span
                            key={label}
                            className={`rounded-lg border px-2 py-0.5 ${stateBadge(val)}`}
                          >
                            {label}: {stateLabel(val)}
                          </span>
                        ))}
                      </div>
                    )}
                    {checks.length > 0 && (
                      <div className="flex flex-wrap gap-1.5">
                        {checks.map((c) => (
                          <span
                            key={c.name}
                            className={`rounded-full px-2 py-0.5 text-[10px] font-medium ${
                              c.passed
                                ? 'bg-emerald-50 text-emerald-700 dark:bg-emerald-950/50 dark:text-emerald-300'
                                : 'bg-amber-50 text-amber-700 dark:bg-amber-950/50 dark:text-amber-300'
                            }`}
                          >
                            {c.passed ? '✓' : '⚠'} {c.name.replace(/_/g, ' ')}
                          </span>
                        ))}
                      </div>
                    )}
                    {(notExecReasons.length > 0 || execLogs.some((l) => l.error_message || l.stderr)) && (
                      <details className="text-xs text-slate-600 dark:text-slate-300">
                        <summary className="cursor-pointer font-medium text-amber-700 dark:text-amber-300">
                          Verification details & reasons
                        </summary>
                        <div className="mt-2 rounded-xl bg-white dark:bg-slate-950 border border-slate-200 dark:border-slate-800 p-2.5 space-y-1.5 text-[11px]">
                          {notExecReasons.map((r, ri) => (
                            <div key={`ne-${ri}`} className="text-amber-700 dark:text-amber-300">
                              • {r}
                            </div>
                          ))}
                          {execLogs.map((l, li) => (
                            <div key={li} className="space-y-0.5">
                              <div className="font-semibold capitalize text-slate-700 dark:text-slate-200">
                                {l.stage}: {l.status?.replace(/_/g, ' ')}
                              </div>
                              {l.error_message && <div className="text-slate-500">{l.error_message}</div>}
                              {l.stderr && <pre className="overflow-x-auto text-[10px] text-rose-600 dark:text-rose-400">{l.stderr}</pre>}
                            </div>
                          ))}
                        </div>
                      </details>
                    )}
                    {art.files?.length > 0 && (
                      <details className="text-xs text-slate-600 dark:text-slate-300">
                        <summary className="cursor-pointer font-medium text-blue-700 dark:text-sky-300">
                          View generated file structure ({art.files.length})
                        </summary>
                        <ul className="mt-2 max-h-48 overflow-y-auto rounded-xl bg-white dark:bg-slate-950 border border-slate-200 dark:border-slate-800 p-2.5 space-y-1 font-mono text-[11px]">
                          {art.files.map((fp) => (
                            <li key={fp} className="truncate">
                              {fp}
                            </li>
                          ))}
                        </ul>
                      </details>
                    )}
                  </div>
                );
              }

              if (art.type === 'workspace_changes') {
                const edits = art.edits || [];
                const verifStatus = art.verification?.overall_status || null;
                const badgeFor = (action) => {
                  if (action === 'create') {
                    return {
                      label: 'A',
                      cls: 'bg-emerald-100 text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300',
                    };
                  }
                  if (action === 'delete') {
                    return {
                      label: 'D',
                      cls: 'bg-rose-100 text-rose-700 dark:bg-rose-950/60 dark:text-rose-300',
                    };
                  }
                  return {
                    label: 'M',
                    cls: 'bg-amber-100 text-amber-700 dark:bg-amber-950/60 dark:text-amber-300',
                  };
                };
                return (
                  <div
                    key={art.change_id || `ws-edit-${idx}`}
                    className="rounded-2xl border border-amber-200 dark:border-amber-800/60 bg-amber-50/40 dark:bg-slate-900 p-3.5 space-y-2.5 max-w-xl"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex items-center gap-2 min-w-0 text-xs font-semibold text-slate-900 dark:text-white">
                        <Code2 className="h-4 w-4 shrink-0 text-violet-600 dark:text-violet-400" />
                        <span className="truncate">{art.workspace_name || 'Project'}</span>
                        <span className="rounded-md bg-amber-100 dark:bg-amber-950/70 px-1.5 py-0.5 text-[10px] font-semibold text-amber-800 dark:text-amber-300">
                          {edits.length} staged
                        </span>
                      </div>
                      {verifStatus && (
                        <span className="rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 px-1.5 py-0.5 text-[10px] font-medium text-slate-600 dark:text-slate-300">
                          {verifStatus}
                        </span>
                      )}
                    </div>
                    {edits.length > 0 && (
                      <details className="text-xs text-slate-600 dark:text-slate-300">
                        <summary className="cursor-pointer font-medium text-blue-700 dark:text-sky-300">
                          View staged diffs ({edits.length} {edits.length === 1 ? 'file' : 'files'})
                        </summary>
                        <div className="mt-2 space-y-2">
                          {edits.map((edit) => {
                            const b = badgeFor(edit.action);
                            return (
                              <div
                                key={edit.path}
                                className="overflow-hidden rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950"
                              >
                                <div className="flex items-center gap-2 px-2.5 py-1.5 border-b border-slate-100 dark:border-slate-800">
                                  <span
                                    className={`shrink-0 rounded px-1.5 py-0.5 text-[10px] font-bold ${b.cls}`}
                                  >
                                    {b.label}
                                  </span>
                                  <span className="truncate font-mono text-[11px] text-slate-700 dark:text-slate-200">
                                    {edit.path}
                                  </span>
                                </div>
                                {edit.diff && (
                                  <pre className="max-h-48 overflow-auto bg-slate-950 p-2 font-mono text-[11px] leading-4 text-slate-200">
                                    {edit.diff.split('\n').map((line, li) => {
                                      let cls = 'text-slate-300';
                                      if (line.startsWith('+') && !line.startsWith('+++')) {
                                        cls = 'text-emerald-300 bg-emerald-950/50';
                                      } else if (line.startsWith('-') && !line.startsWith('---')) {
                                        cls = 'text-rose-300 bg-rose-950/50';
                                      } else if (line.startsWith('@@')) {
                                        cls = 'text-sky-300';
                                      }
                                      return (
                                        <div key={li} className={cls}>
                                          {line || ' '}
                                        </div>
                                      );
                                    })}
                                  </pre>
                                )}
                              </div>
                            );
                          })}
                        </div>
                      </details>
                    )}
                  </div>
                );
              }

              if (art.type === 'html_preview' && art.html) {
                return (
                  <div
                    key={`preview-${idx}`}
                    className="rounded-2xl border border-blue-200 dark:border-violet-800/50 bg-sky-50/50 dark:bg-slate-900 p-3"
                  >
                    <div className="flex items-center justify-between gap-3">
                      <div className="flex items-center gap-2 text-xs font-medium text-slate-700 dark:text-slate-200">
                        <Code2 className="h-4 w-4 text-violet-600 dark:text-violet-400" />
                        <span>{art.title || 'Interactive Preview'}</span>
                      </div>
                      <button
                        type="button"
                        onClick={() => setPreviewHtml(previewHtml ? null : art.html)}
                        className="inline-flex items-center gap-1 rounded-lg bg-white dark:bg-slate-800 border border-slate-200 dark:border-slate-700 px-2.5 py-1 text-xs font-medium text-blue-600 dark:text-sky-300 hover:bg-sky-50"
                      >
                        <ExternalLink className="h-3 w-3" />
                        {previewHtml ? 'Hide preview' : 'Open preview'}
                      </button>
                    </div>
                    {previewHtml && (
                      <iframe
                        title="Generated Preview"
                        sandbox="allow-scripts"
                        srcDoc={previewHtml}
                        className="mt-3 h-72 w-full rounded-xl border border-slate-200 dark:border-slate-700 bg-white"
                      />
                    )}
                  </div>
                );
              }

              return null;
            })}
          </div>
        )}

        {displayContent && (
          <div className="space-y-1 px-1">
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={() => handleToggleSpeak(displayContent)}
                aria-label={
                  ttsState === 'playing'
                    ? 'Stop audio playback'
                    : ttsState === 'loading'
                    ? 'Cancel audio generation'
                    : 'Read aloud'
                }
                className={`inline-flex items-center gap-1.5 rounded-lg px-2 py-1 text-xs transition-colors ${
                  ttsState === 'playing'
                    ? 'bg-rose-50 text-rose-600 dark:bg-rose-950/40 dark:text-rose-300'
                    : ttsState === 'loading'
                    ? 'bg-violet-50 text-violet-600 dark:bg-violet-950/40 dark:text-violet-300'
                    : 'text-slate-400 hover:text-blue-600 dark:hover:text-violet-300 hover:bg-slate-100 dark:hover:bg-slate-800'
                }`}
                title={ttsState === 'playing' ? 'Stop' : ttsState === 'loading' ? 'Cancel' : 'Read aloud'}
              >
                {ttsState === 'loading' ? (
                  <>
                    <Loader2 className="h-3.5 w-3.5 animate-spin" />
                    <span>Loading...</span>
                  </>
                ) : ttsState === 'playing' ? (
                  <>
                    <Square className="h-3 w-3 fill-current" />
                    <span>Stop</span>
                  </>
                ) : (
                  <>
                    <Volume2 className="h-3.5 w-3.5" />
                    <span>Listen</span>
                  </>
                )}
              </button>
            </div>
            {ttsError && (
              <p role="alert" className="text-[11px] text-rose-600 dark:text-rose-400">
                {ttsError}
              </p>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
