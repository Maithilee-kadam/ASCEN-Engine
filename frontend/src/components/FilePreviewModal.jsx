import { useEffect, useState } from 'react';
import { AlertCircle, FileText, X } from 'lucide-react';
import DocumentPreview from './DocumentPreview';
import DownloadButton from './DownloadButton';

export default function FilePreviewModal({
  open,
  filename,
  formatLabel = '',
  metaText = '',
  downloadUrl = '',
  pdfBlobUrl = '',
  previewData = null,
  loading = false,
  error = '',
  onClose,
}) {
  const [downloadError, setDownloadError] = useState('');

  useEffect(() => {
    if (!open) {
      setDownloadError('');
      return undefined;
    }
    const onKeyDown = (e) => {
      if (e.key === 'Escape') {
        onClose?.();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [open, onClose]);

  useEffect(() => {
    setDownloadError('');
  }, [filename, downloadUrl]);

  if (!open) return null;

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label={`Preview ${filename}`}
      data-testid="file-preview-modal"
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/75 backdrop-blur-sm p-3 sm:p-6"
      onClick={onClose}
    >
      <div
        className="flex h-[86vh] w-full max-w-5xl flex-col overflow-hidden rounded-2xl border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-900 shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center justify-between gap-3 border-b border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 px-4 py-3 shrink-0">
          <div className="flex items-center gap-2.5 min-w-0">
            <FileText className="h-4 w-4 shrink-0 text-blue-600 dark:text-violet-400" />
            <span className="truncate text-sm font-semibold text-slate-900 dark:text-white">
              {filename}
            </span>
            {formatLabel && (
              <span className="hidden sm:inline-flex shrink-0 items-center rounded-md border border-slate-200 dark:border-slate-700 bg-slate-100 dark:bg-slate-800 px-1.5 py-0.5 text-[10px] font-semibold text-slate-600 dark:text-slate-300">
                {formatLabel}
              </span>
            )}
            {metaText && (
              <span className="hidden md:inline shrink-0 text-xs text-slate-500 dark:text-slate-400">
                · {metaText}
              </span>
            )}
          </div>
          <div className="flex items-center gap-2 shrink-0">
            {downloadUrl && (
              <DownloadButton
                url={downloadUrl}
                filename={filename}
                onError={setDownloadError}
              />
            )}
            <button
              type="button"
              onClick={onClose}
              aria-label="Close preview"
              className="rounded-lg p-1.5 text-slate-500 hover:bg-slate-100 hover:text-slate-800 dark:text-slate-400 dark:hover:bg-slate-800 dark:hover:text-white transition-colors"
            >
              <X className="h-4 w-4" />
            </button>
          </div>
        </div>

        {downloadError && (
          <div
            role="alert"
            aria-live="assertive"
            data-testid="modal-download-error"
            className="flex items-center justify-between gap-2 border-b border-rose-200 dark:border-rose-800/60 bg-rose-50 dark:bg-rose-950/40 px-4 py-2 text-xs text-rose-700 dark:text-rose-300 shrink-0"
          >
            <div className="flex items-center gap-2 min-w-0">
              <AlertCircle className="h-4 w-4 shrink-0" />
              <span className="truncate">{downloadError}</span>
            </div>
            <button
              type="button"
              onClick={() => setDownloadError('')}
              aria-label="Dismiss download error"
              className="rounded p-0.5 hover:bg-rose-100 dark:hover:bg-rose-900/60 transition-colors"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          </div>
        )}

        <div className="flex-1 min-h-0 p-3 sm:p-4 overflow-hidden">
          <DocumentPreview
            filename={filename}
            pdfBlobUrl={pdfBlobUrl}
            previewData={previewData}
            loading={loading}
            error={error}
          />
        </div>
      </div>
    </div>
  );
}
