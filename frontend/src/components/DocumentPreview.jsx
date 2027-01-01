import { useState } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import {
  AlertCircle,
  ChevronLeft,
  ChevronRight,
  FileArchive,
  FileText,
  Folder,
  Loader2,
  Presentation,
} from 'lucide-react';

function formatBytes(bytes) {
  const n = Number(bytes);
  if (!Number.isFinite(n) || n <= 0) return '0 B';
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(n >= 10240 ? 0 : 1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

function SafeTable({ columns = [], rows = [], truncated = false, totalRows = null }) {
  return (
    <div className="flex flex-col h-full min-h-0">
      <div className="flex-1 overflow-auto rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950">
        <table className="min-w-full border-collapse text-xs">
          {columns.length > 0 && (
            <thead className="sticky top-0 z-10 bg-slate-100 dark:bg-slate-800 text-slate-800 dark:text-slate-100">
              <tr>
                <th className="border-b border-r border-slate-200 dark:border-slate-700 px-2.5 py-2 text-center font-mono text-[10px] text-slate-400 w-10">
                  #
                </th>
                {columns.map((col, ci) => (
                  <th
                    key={ci}
                    className="border-b border-r border-slate-200 dark:border-slate-700 px-3 py-2 text-left font-semibold whitespace-nowrap"
                  >
                    {col || `Column ${ci + 1}`}
                  </th>
                ))}
              </tr>
            </thead>
          )}
          <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
            {rows.length === 0 ? (
              <tr>
                <td
                  colSpan={Math.max(columns.length + 1, 1)}
                  className="px-4 py-8 text-center text-slate-400"
                >
                  No data rows to display.
                </td>
              </tr>
            ) : (
              rows.map((row, ri) => (
                <tr
                  key={ri}
                  className="hover:bg-sky-50/50 dark:hover:bg-slate-900/70 transition-colors"
                >
                  <td className="border-r border-slate-100 dark:border-slate-800 px-2.5 py-1.5 text-center font-mono text-[10px] text-slate-400 bg-slate-50/60 dark:bg-slate-900/40">
                    {ri + 1}
                  </td>
                  {row.map((cell, ci) => (
                    <td
                      key={ci}
                      className="border-r border-slate-100 dark:border-slate-800 px-3 py-1.5 text-slate-700 dark:text-slate-200 whitespace-nowrap max-w-[260px] truncate"
                      title={String(cell ?? '')}
                    >
                      {String(cell ?? '')}
                    </td>
                  ))}
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
      {(truncated || typeof totalRows === 'number') && (
        <div className="mt-2 flex items-center justify-between text-[11px] text-slate-500 dark:text-slate-400">
          <span>
            Showing {rows.length}
            {typeof totalRows === 'number' ? ` of ${totalRows}` : ''} row(s)
          </span>
          {truncated && <span>Preview truncated for safety. Download file to view all rows.</span>}
        </div>
      )}
    </div>
  );
}

function SlideDeckPreview({ slides = [], slideCount = 0 }) {
  const [activeIdx, setActiveIdx] = useState(0);
  if (!slides.length) {
    return (
      <div className="flex h-full items-center justify-center text-sm text-slate-400">
        No slides found in this presentation.
      </div>
    );
  }
  const safeIdx = Math.min(activeIdx, slides.length - 1);
  const slide = slides[safeIdx];
  const isTitleSlide = safeIdx === 0;

  return (
    <div className="flex flex-col h-full gap-4">
      <div
        className={`flex-1 flex flex-col justify-center rounded-2xl border shadow-lg p-8 sm:p-12 overflow-auto ${
          isTitleSlide
            ? 'border-indigo-700/40 bg-gradient-to-br from-slate-900 via-indigo-950 to-slate-900 text-white'
            : 'border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 text-slate-900 dark:text-slate-100'
        }`}
      >
        <div className="max-w-3xl mx-auto w-full space-y-5">
          <div className="text-[11px] font-semibold uppercase tracking-widest opacity-60">
            Slide {slide.number || safeIdx + 1} of {slideCount || slides.length}
          </div>
          <h2
            className={`font-bold tracking-tight ${
              isTitleSlide ? 'text-2xl sm:text-4xl text-white' : 'text-xl sm:text-2xl text-indigo-950 dark:text-white'
            }`}
          >
            {slide.title}
          </h2>
          {slide.subtitle && (
            <p className={isTitleSlide ? 'text-base sm:text-lg text-indigo-200' : 'text-sm font-medium text-slate-500 dark:text-slate-400'}>
              {slide.subtitle}
            </p>
          )}
          {slide.bullets?.length > 0 && (
            <ul className="space-y-2.5 pt-2">
              {slide.bullets.map((b, bi) => (
                <li
                  key={bi}
                  className={`flex items-start gap-2.5 text-sm sm:text-base leading-relaxed ${
                    isTitleSlide ? 'text-slate-200' : 'text-slate-700 dark:text-slate-200'
                  }`}
                >
                  <span className="mt-2 h-1.5 w-1.5 shrink-0 rounded-full bg-indigo-500" />
                  <span>{b}</span>
                </li>
              ))}
            </ul>
          )}
        </div>
      </div>

      <div className="flex items-center justify-between gap-3 shrink-0">
        <button
          type="button"
          onClick={() => setActiveIdx((i) => Math.max(0, i - 1))}
          disabled={safeIdx === 0}
          className="inline-flex items-center gap-1 rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 px-3 py-1.5 text-xs font-medium text-slate-700 dark:text-slate-200 hover:bg-slate-50 dark:hover:bg-slate-700 disabled:opacity-40"
        >
          <ChevronLeft className="h-3.5 w-3.5" />
          Previous
        </button>

        <div className="flex items-center gap-1.5 overflow-x-auto max-w-full px-1">
          {slides.map((s, idx) => (
            <button
              key={idx}
              type="button"
              onClick={() => setActiveIdx(idx)}
              className={`h-7 min-w-[28px] rounded-lg px-2 text-xs font-semibold transition-colors ${
                idx === safeIdx
                  ? 'ascen-gradient text-white shadow-sm'
                  : 'border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 text-slate-600 dark:text-slate-300 hover:bg-slate-50 dark:hover:bg-slate-700'
              }`}
              aria-label={`Go to slide ${idx + 1}`}
            >
              {idx + 1}
            </button>
          ))}
        </div>

        <button
          type="button"
          onClick={() => setActiveIdx((i) => Math.min(slides.length - 1, i + 1))}
          disabled={safeIdx === slides.length - 1}
          className="inline-flex items-center gap-1 rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 px-3 py-1.5 text-xs font-medium text-slate-700 dark:text-slate-200 hover:bg-slate-50 dark:hover:bg-slate-700 disabled:opacity-40"
        >
          Next
          <ChevronRight className="h-3.5 w-3.5" />
        </button>
      </div>
    </div>
  );
}

function XlsxPreview({ sheets = [] }) {
  const [sheetIdx, setSheetIdx] = useState(0);
  if (!sheets.length) {
    return (
      <div className="flex h-full items-center justify-center text-sm text-slate-400">
        No worksheets found.
      </div>
    );
  }
  const active = sheets[Math.min(sheetIdx, sheets.length - 1)];
  return (
    <div className="flex flex-col h-full gap-3 min-h-0">
      {sheets.length > 1 && (
        <div className="flex flex-wrap items-center gap-1.5 shrink-0">
          {sheets.map((s, idx) => (
            <button
              key={s.name || idx}
              type="button"
              onClick={() => setSheetIdx(idx)}
              className={`rounded-lg px-3 py-1.5 text-xs font-semibold transition-colors ${
                idx === sheetIdx
                  ? 'ascen-gradient text-white shadow-sm'
                  : 'border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 text-slate-600 dark:text-slate-300 hover:bg-slate-50 dark:hover:bg-slate-700'
              }`}
            >
              {s.name}
            </button>
          ))}
        </div>
      )}
      <div className="flex-1 min-h-0">
        <SafeTable
          columns={active.columns || []}
          rows={active.rows || []}
          truncated={active.truncated}
          totalRows={active.total_rows}
        />
      </div>
    </div>
  );
}

function DocxPreview({ blocks = [], truncated = false }) {
  if (!blocks.length) {
    return (
      <div className="flex h-full items-center justify-center text-sm text-slate-400">
        This Word document contains no readable text blocks.
      </div>
    );
  }
  return (
    <div className="h-full overflow-y-auto rounded-2xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 p-6 sm:p-10">
      <div className="mx-auto max-w-3xl space-y-3 text-sm text-slate-800 dark:text-slate-100">
        {blocks.map((blk, i) => {
          if (blk.type === 'heading') {
            if (blk.level === 1) {
              return <h1 key={i} className="text-xl font-bold text-indigo-950 dark:text-white pt-3 pb-1 border-b border-slate-200 dark:border-slate-800">{blk.text}</h1>;
            }
            if (blk.level === 2) {
              return <h2 key={i} className="text-lg font-bold text-indigo-900 dark:text-sky-200 pt-2">{blk.text}</h2>;
            }
            return <h3 key={i} className="text-base font-semibold text-slate-800 dark:text-slate-200 pt-1">{blk.text}</h3>;
          }
          if (blk.type === 'bullet') {
            return (
              <div key={i} className="flex items-start gap-2.5 pl-3">
                <span className="mt-2 h-1.5 w-1.5 shrink-0 rounded-full bg-indigo-500" />
                <span className="leading-relaxed">{blk.text}</span>
              </div>
            );
          }
          if (blk.type === 'number') {
            return (
              <div key={i} className="pl-3 leading-relaxed">
                • {blk.text}
              </div>
            );
          }
          if (blk.type === 'table' && Array.isArray(blk.rows)) {
            return (
              <div key={i} className="overflow-x-auto my-3 rounded-xl border border-slate-200 dark:border-slate-700">
                <table className="min-w-full text-xs divide-y divide-slate-200 dark:divide-slate-700">
                  {blk.rows.map((row, ri) => (
                    <tr
                      key={ri}
                      className={
                        ri === 0
                          ? 'bg-indigo-950 text-white font-semibold'
                          : ri % 2 === 0
                          ? 'bg-slate-50 dark:bg-slate-900'
                          : 'bg-white dark:bg-slate-950'
                      }
                    >
                      {row.map((cell, ci) => (
                        <td key={ci} className="px-3 py-2 border-r last:border-r-0 border-slate-200/60 dark:border-slate-800">
                          {cell}
                        </td>
                      ))}
                    </tr>
                  ))}
                </table>
              </div>
            );
          }
          return (
            <p key={i} className="leading-relaxed text-slate-700 dark:text-slate-200">
              {blk.text}
            </p>
          );
        })}
        {truncated && (
          <p className="pt-4 text-xs text-slate-400 italic">
            Preview truncated. Download the DOCX file to view the full document.
          </p>
        )}
      </div>
    </div>
  );
}

function ZipPreview({ entries = [], fileCount = 0, uncompressedBytes = 0, truncated = false }) {
  return (
    <div className="flex flex-col h-full gap-3 min-h-0">
      <div className="flex flex-wrap items-center gap-3 text-xs text-slate-600 dark:text-slate-300 shrink-0">
        <span className="inline-flex items-center gap-1.5 font-semibold">
          <FileArchive className="h-4 w-4 text-violet-500" />
          {fileCount} {fileCount === 1 ? 'file' : 'files'}
        </span>
        <span className="text-slate-400">·</span>
        <span>Uncompressed: {formatBytes(uncompressedBytes)}</span>
      </div>
      <div className="flex-1 overflow-auto rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 divide-y divide-slate-100 dark:divide-slate-800">
        {entries.map((entry, idx) => (
          <div key={entry.path || idx} className="flex items-center justify-between gap-3 px-3.5 py-2 text-xs">
            <div className="flex items-center gap-2 min-w-0">
              {entry.is_dir ? (
                <Folder className="h-3.5 w-3.5 shrink-0 text-amber-500" />
              ) : (
                <FileText className="h-3.5 w-3.5 shrink-0 text-slate-400" />
              )}
              <span className="truncate font-mono text-[11px] text-slate-700 dark:text-slate-200">
                {entry.path}
              </span>
            </div>
            {!entry.is_dir && (
              <span className="shrink-0 font-mono text-[10px] text-slate-400">
                {formatBytes(entry.size_bytes)}
              </span>
            )}
          </div>
        ))}
      </div>
      {truncated && (
        <div className="text-[11px] text-slate-400">
          Archive listing truncated. Download the ZIP to inspect all entries.
        </div>
      )}
    </div>
  );
}

/**
 * Safe document preview renderer supporting:
 * PDF (blob iframe), DOCX, PPTX (slides), XLSX (multi-sheet), CSV (table),
 * Markdown (ReactMarkdown — no raw HTML), TXT/code (escaped monospace), and ZIP (listing).
 */
export default function DocumentPreview({
  filename,
  pdfBlobUrl = '',
  previewData = null,
  loading = false,
  error = '',
}) {
  if (loading) {
    return (
      <div className="flex h-full items-center justify-center gap-2 text-sm text-slate-500 dark:text-slate-400">
        <Loader2 className="h-5 w-5 animate-spin text-blue-500" />
        <span>Loading preview...</span>
      </div>
    );
  }

  if (error) {
    return (
      <div className="flex h-full flex-col items-center justify-center gap-2 text-center p-6 text-rose-600 dark:text-rose-400">
        <AlertCircle className="h-7 w-7" />
        <p className="text-sm font-medium">{error}</p>
      </div>
    );
  }

  if (pdfBlobUrl) {
    return (
      <iframe
        title={`PDF Preview: ${filename}`}
        src={pdfBlobUrl}
        className="h-full w-full rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-100 dark:bg-slate-950"
      />
    );
  }

  if (!previewData) {
    return (
      <div className="flex h-full items-center justify-center text-sm text-slate-400">
        Preview is not available for this file.
      </div>
    );
  }

  switch (previewData.kind) {
    case 'docx':
      return <DocxPreview blocks={previewData.blocks} truncated={previewData.truncated} />;
    case 'pptx':
      return <SlideDeckPreview slides={previewData.slides} slideCount={previewData.slide_count} />;
    case 'xlsx':
      return <XlsxPreview sheets={previewData.sheets} />;
    case 'csv':
      return (
        <SafeTable
          columns={previewData.columns}
          rows={previewData.rows}
          truncated={previewData.truncated}
          totalRows={previewData.total_rows}
        />
      );
    case 'zip':
      return (
        <ZipPreview
          entries={previewData.entries}
          fileCount={previewData.file_count}
          uncompressedBytes={previewData.uncompressed_bytes}
          truncated={previewData.truncated}
        />
      );
    case 'markdown':
      return (
        <div className="h-full overflow-y-auto rounded-2xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 p-6 sm:p-8">
          <div className="prose prose-sm dark:prose-invert max-w-3xl mx-auto">
            <ReactMarkdown remarkPlugins={[remarkGfm]}>
              {previewData.text || ''}
            </ReactMarkdown>
          </div>
          {previewData.truncated && (
            <p className="mt-4 text-xs text-slate-400 italic">
              Preview truncated. Download the file to view full contents.
            </p>
          )}
        </div>
      );
    case 'text':
    case 'code':
      return (
        <div className="flex flex-col h-full min-h-0">
          <pre className="flex-1 overflow-auto rounded-2xl border border-slate-200 dark:border-slate-700 bg-slate-950 p-4 font-mono text-xs leading-relaxed text-slate-100 whitespace-pre-wrap">
            {previewData.text || ''}
          </pre>
          {previewData.truncated && (
            <div className="mt-2 text-[11px] text-slate-400">
              Preview truncated. Download the file to view full contents.
            </div>
          )}
        </div>
      );
    case 'pdf':
      return (
        <div className="h-full overflow-y-auto rounded-2xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 p-6">
          <pre className="whitespace-pre-wrap font-sans text-sm leading-relaxed text-slate-800 dark:text-slate-100">
            {previewData.text_excerpt || 'No extractable text found in this PDF.'}
          </pre>
        </div>
      );
    default:
      return (
        <div className="flex h-full flex-col items-center justify-center gap-2 text-center p-6 text-slate-500 dark:text-slate-400">
          <Presentation className="h-8 w-8 opacity-40" />
          <p className="text-sm">{previewData.message || 'Inline preview is not available. Use Download to open this file.'}</p>
        </div>
      );
  }
}
