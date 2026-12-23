import { useEffect, useState } from 'react';
import {
  AlertCircle,
  Check,
  CheckCircle2,
  Download,
  Eye,
  FileArchive,
  FileCode2,
  FileJson,
  FileSpreadsheet,
  FileText,
  Loader2,
  Presentation,
  X,
} from 'lucide-react';
import { api } from '../services/api';

function formatBytes(bytes) {
  const n = Number(bytes);
  if (!Number.isFinite(n) || n <= 0) return '0 B';
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(n >= 10240 ? 0 : 1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

function getFormatStyle(extension) {
  const ext = (extension || '').toLowerCase();
  if (ext === '.pdf') {
    return {
      Icon: FileText,
      label: 'PDF',
      iconBg: 'bg-rose-50 dark:bg-rose-950/50 border-rose-200 dark:border-rose-800/60 text-rose-600 dark:text-rose-400',
      badge: 'bg-rose-50 dark:bg-rose-950/40 text-rose-700 dark:text-rose-300 border-rose-200/80 dark:border-rose-800/60',
    };
  }
  if (ext === '.docx') {
    return {
      Icon: FileText,
      label: 'DOCX',
      iconBg: 'bg-blue-50 dark:bg-blue-950/50 border-blue-200 dark:border-blue-800/60 text-blue-600 dark:text-blue-400',
      badge: 'bg-blue-50 dark:bg-blue-950/40 text-blue-700 dark:text-blue-300 border-blue-200/80 dark:border-blue-800/60',
    };
  }
  if (ext === '.xlsx') {
    return {
      Icon: FileSpreadsheet,
      label: 'XLSX',
      iconBg: 'bg-emerald-50 dark:bg-emerald-950/50 border-emerald-200 dark:border-emerald-800/60 text-emerald-600 dark:text-emerald-400',
      badge: 'bg-emerald-50 dark:bg-emerald-950/40 text-emerald-700 dark:text-emerald-300 border-emerald-200/80 dark:border-emerald-800/60',
    };
  }
  if (ext === '.csv') {
    return {
      Icon: FileSpreadsheet,
      label: 'CSV',
      iconBg: 'bg-teal-50 dark:bg-teal-950/50 border-teal-200 dark:border-teal-800/60 text-teal-600 dark:text-teal-400',
      badge: 'bg-teal-50 dark:bg-teal-950/40 text-teal-700 dark:text-teal-300 border-teal-200/80 dark:border-teal-800/60',
    };
  }
  if (ext === '.pptx') {
    return {
      Icon: Presentation,
      label: 'PPTX',
      iconBg: 'bg-amber-50 dark:bg-amber-950/50 border-amber-200 dark:border-amber-800/60 text-amber-600 dark:text-amber-400',
      badge: 'bg-amber-50 dark:bg-amber-950/40 text-amber-700 dark:text-amber-300 border-amber-200/80 dark:border-amber-800/60',
    };
  }
  if (ext === '.zip') {
    return {
      Icon: FileArchive,
      label: 'ZIP',
      iconBg: 'bg-violet-50 dark:bg-violet-950/50 border-violet-200 dark:border-violet-800/60 text-violet-600 dark:text-violet-400',
      badge: 'bg-violet-50 dark:bg-violet-950/40 text-violet-700 dark:text-violet-300 border-violet-200/80 dark:border-violet-800/60',
    };
  }
  if (ext === '.json') {
    return {
      Icon: FileJson,
      label: 'JSON',
      iconBg: 'bg-cyan-50 dark:bg-cyan-950/50 border-cyan-200 dark:border-cyan-800/60 text-cyan-600 dark:text-cyan-400',
      badge: 'bg-cyan-50 dark:bg-cyan-950/40 text-cyan-700 dark:text-cyan-300 border-cyan-200/80 dark:border-cyan-800/60',
    };
  }
  if (['.py', '.js', '.html', '.css'].includes(ext)) {
    return {
      Icon: FileCode2,
      label: ext.replace('.', '').toUpperCase(),
      iconBg: 'bg-sky-50 dark:bg-sky-950/50 border-sky-200 dark:border-sky-800/60 text-sky-600 dark:text-sky-400',
      badge: 'bg-sky-50 dark:bg-sky-950/40 text-sky-700 dark:text-sky-300 border-sky-200/80 dark:border-sky-800/60',
    };
  }
  return {
    Icon: FileText,
    label: (ext || '.file').replace('.', '').toUpperCase(),
    iconBg: 'bg-slate-100 dark:bg-slate-800 border-slate-200 dark:border-slate-700 text-slate-600 dark:text-slate-300',
    badge: 'bg-slate-100 dark:bg-slate-800 text-slate-700 dark:text-slate-300 border-slate-200 dark:border-slate-700',
  };
}

function buildMetaSummary(ext, meta) {
  if (!meta || typeof meta !== 'object') return [];
  const parts = [];
  if (ext === '.pdf' && meta.page_count) {
    parts.push(`${meta.page_count} ${meta.page_count === 1 ? 'page' : 'pages'}`);
  }
  if (ext === '.xlsx') {
    if (meta.sheet_count) parts.push(`${meta.sheet_count} ${meta.sheet_count === 1 ? 'sheet' : 'sheets'}`);
    if (typeof meta.row_count === 'number') parts.push(`${meta.row_count} rows`);
  }
  if (ext === '.csv' && typeof meta.row_count === 'number') {
    parts.push(`${meta.row_count} rows`);
  }
  if (ext === '.pptx' && meta.slide_count) {
    parts.push(`${meta.slide_count} ${meta.slide_count === 1 ? 'slide' : 'slides'}`);
  }
  if (ext === '.zip' && meta.file_count) {
    parts.push(`${meta.file_count} ${meta.file_count === 1 ? 'file' : 'files'}`);
  }
  return parts;
}

export default function GeneratedFileCard({ artifact }) {
  const [downloadState, setDownloadState] = useState('idle'); // idle | downloading | done | error
  const [downloadError, setDownloadError] = useState('');
  const [previewState, setPreviewState] = useState('idle'); // idle | loading | open | error
  const [previewUrl, setPreviewUrl] = useState('');
  const [previewError, setPreviewError] = useState('');

  const filename = artifact.filename || artifact.name || 'download';
  const dotIdx = filename.lastIndexOf('.');
  const extension = artifact.extension || (dotIdx >= 0 ? filename.slice(dotIdx).toLowerCase() : '');
  const style = getFormatStyle(extension);
  const { Icon } = style;
  const status = (artifact.status || 'ready').toLowerCase();
  const isFailed = status === 'failed' || status === 'error';
  const isPending = status === 'generating' || status === 'pending';
  const isPdf = extension === '.pdf';
  const meta = artifact.metadata || {};
  const metaParts = buildMetaSummary(extension, meta);
  const zipEntries = extension === '.zip' && Array.isArray(meta.files) ? meta.files : [];
  const dlUrl = artifact.download_url || artifact.url || (artifact.file_id ? `/api/v1/files/${artifact.file_id}/download` : '');

  useEffect(() => {
    return () => {
      if (previewUrl) {
        URL.revokeObjectURL(previewUrl);
      }
    };
  }, [previewUrl]);

  useEffect(() => {
    if (previewState !== 'open') return undefined;
    const onKeyDown = (e) => {
      if (e.key === 'Escape') {
        setPreviewState('idle');
        setPreviewUrl((prev) => {
          if (prev) URL.revokeObjectURL(prev);
          return '';
        });
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [previewState]);

  const closePreview = () => {
    setPreviewState('idle');
    setPreviewUrl((prev) => {
      if (prev) URL.revokeObjectURL(prev);
      return '';
    });
  };

  const handlePreview = async () => {
    if (!dlUrl || previewState === 'loading') return;
    if (previewState === 'open') {
      closePreview();
      return;
    }
    setPreviewState('loading');
    setPreviewError('');
    try {
      const blob = await api.fetchFileBlob(dlUrl);
      const pdfBlob =
        blob.type === 'application/pdf' ? blob : new Blob([blob], { type: 'application/pdf' });
      const url = URL.createObjectURL(pdfBlob);
      setPreviewUrl((prev) => {
        if (prev) URL.revokeObjectURL(prev);
        return url;
      });
      setPreviewState('open');
    } catch (err) {
      setPreviewState('error');
      setPreviewError(err?.message || 'Could not preview this PDF.');
    }
  };

  const handleDownload = async () => {
    if (!dlUrl || downloadState === 'downloading') return;
    setDownloadState('downloading');
    setDownloadError('');
    try {
      await api.downloadFile(dlUrl, filename);
      setDownloadState('done');
      setTimeout(() => setDownloadState('idle'), 2000);
    } catch (err) {
      setDownloadState('error');
      setDownloadError(err?.message || 'Download failed. Please try again.');
    }
  };

  return (
    <div
      data-testid="generated-file-card"
      className="rounded-2xl border border-slate-200/90 dark:border-slate-700/80 bg-white dark:bg-slate-900 shadow-card p-3.5 max-w-lg space-y-2.5 transition-colors hover:border-blue-300 dark:hover:border-violet-600/60"
    >
      <div className="flex items-center justify-between gap-3">
        <div className="flex items-center gap-3 min-w-0 flex-1">
          <div
            className={`flex h-10 w-10 shrink-0 items-center justify-center rounded-xl border ${style.iconBg}`}
            aria-hidden="true"
          >
            <Icon className="h-5 w-5" />
          </div>
          <div className="min-w-0 flex-1">
            <div
              className="truncate text-sm font-semibold text-slate-900 dark:text-white"
              title={filename}
            >
              {filename}
            </div>
            <div className="mt-0.5 flex flex-wrap items-center gap-1.5 text-[11px] text-slate-500 dark:text-slate-400">
              <span className={`inline-flex items-center rounded-md border px-1.5 py-0.5 text-[10px] font-semibold tracking-wide ${style.badge}`}>
                {style.label}
              </span>
              {artifact.size_bytes > 0 && <span>{formatBytes(artifact.size_bytes)}</span>}
              {metaParts.map((part) => (
                <span key={part}>· {part}</span>
              ))}
              {isFailed ? (
                <span className="inline-flex items-center gap-1 font-medium text-rose-600 dark:text-rose-400">
                  <AlertCircle className="h-3 w-3" />
                  Failed
                </span>
              ) : isPending ? (
                <span className="inline-flex items-center gap-1 font-medium text-amber-600 dark:text-amber-400">
                  <Loader2 className="h-3 w-3 animate-spin" />
                  Generating
                </span>
              ) : (
                <span className="inline-flex items-center gap-1 font-medium text-emerald-600 dark:text-emerald-400">
                  <CheckCircle2 className="h-3 w-3" />
                  Ready
                </span>
              )}
            </div>
          </div>
        </div>

        {!isFailed && !isPending && dlUrl && (
          <div className="flex items-center gap-1.5 shrink-0">
            {isPdf && (
              <button
                type="button"
                onClick={handlePreview}
                disabled={previewState === 'loading'}
                aria-label={`Preview ${filename}`}
                className="inline-flex shrink-0 items-center gap-1.5 rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 px-3 py-1.5 text-xs font-semibold text-slate-700 dark:text-slate-200 hover:bg-slate-50 dark:hover:bg-slate-700 disabled:opacity-60 transition-colors"
              >
                {previewState === 'loading' ? (
                  <>
                    <Loader2 className="h-3.5 w-3.5 animate-spin" />
                    <span>Loading...</span>
                  </>
                ) : (
                  <>
                    <Eye className="h-3.5 w-3.5" />
                    <span>Preview</span>
                  </>
                )}
              </button>
            )}
            <button
              type="button"
              onClick={handleDownload}
              disabled={downloadState === 'downloading'}
              aria-label={`Download ${filename}`}
              className="inline-flex shrink-0 items-center gap-1.5 rounded-xl ascen-gradient px-3 py-1.5 text-xs font-semibold text-white shadow-soft hover:opacity-95 disabled:opacity-60 transition-opacity"
            >
              {downloadState === 'downloading' ? (
                <>
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                  <span>Saving...</span>
                </>
              ) : downloadState === 'done' ? (
                <>
                  <Check className="h-3.5 w-3.5" />
                  <span>Downloaded</span>
                </>
              ) : (
                <>
                  <Download className="h-3.5 w-3.5" />
                  <span>Download</span>
                </>
              )}
            </button>
          </div>
        )}
      </div>

      {(downloadError || previewError) && (
        <div role="alert" className="text-[11px] text-rose-600 dark:text-rose-400 flex items-center gap-1.5">
          <AlertCircle className="h-3.5 w-3.5 shrink-0" />
          <span>{downloadError || previewError}</span>
        </div>
      )}

      {previewState === 'open' && previewUrl && (
        <div
          role="dialog"
          aria-modal="true"
          aria-label={`Preview ${filename}`}
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/70 backdrop-blur-sm p-4"
          onClick={closePreview}
        >
          <div
            className="flex h-[85vh] w-full max-w-4xl flex-col overflow-hidden rounded-2xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 shadow-2xl"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between gap-3 border-b border-slate-200 dark:border-slate-800 px-4 py-3">
              <div className="flex items-center gap-2 min-w-0">
                <FileText className="h-4 w-4 shrink-0 text-rose-600 dark:text-rose-400" />
                <span className="truncate text-sm font-semibold text-slate-900 dark:text-white">
                  {filename}
                </span>
                {meta.page_count ? (
                  <span className="shrink-0 text-xs text-slate-500 dark:text-slate-400">
                    · {meta.page_count} {meta.page_count === 1 ? 'page' : 'pages'}
                  </span>
                ) : null}
              </div>
              <div className="flex items-center gap-2 shrink-0">
                <button
                  type="button"
                  onClick={handleDownload}
                  className="inline-flex items-center gap-1.5 rounded-xl ascen-gradient px-3 py-1.5 text-xs font-semibold text-white shadow-soft"
                >
                  <Download className="h-3.5 w-3.5" />
                  <span>Download</span>
                </button>
                <button
                  type="button"
                  onClick={closePreview}
                  aria-label="Close PDF preview"
                  className="rounded-lg p-1.5 text-slate-500 hover:bg-slate-100 hover:text-slate-800 dark:text-slate-400 dark:hover:bg-slate-800 dark:hover:text-white"
                >
                  <X className="h-4 w-4" />
                </button>
              </div>
            </div>
            <iframe
              title={`PDF Preview: ${filename}`}
              src={previewUrl}
              className="flex-1 w-full bg-slate-100 dark:bg-slate-950"
            />
          </div>
        </div>
      )}

      {zipEntries.length > 0 && (
        <details className="text-xs text-slate-600 dark:text-slate-300">
          <summary className="cursor-pointer font-medium text-blue-700 dark:text-sky-300">
            View archive contents ({zipEntries.length})
          </summary>
          <ul className="mt-2 max-h-40 overflow-y-auto rounded-xl bg-slate-50 dark:bg-slate-950 border border-slate-200 dark:border-slate-800 p-2.5 space-y-1 font-mono text-[11px]">
            {zipEntries.map((fp) => (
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
