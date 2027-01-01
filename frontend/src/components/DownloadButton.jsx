import { useState } from 'react';
import { Check, Download, Loader2 } from 'lucide-react';
import { api } from '../services/api';

export default function DownloadButton({
  url,
  filename = 'download',
  label = 'Download',
  variant = 'primary', // primary | secondary
  className = '',
  onError,
}) {
  const [state, setState] = useState('idle'); // idle | downloading | done | error

  const handleClick = async () => {
    if (!url || state === 'downloading') return;
    setState('downloading');
    onError?.('');
    try {
      await api.downloadFile(url, filename);
      setState('done');
      setTimeout(() => setState('idle'), 2000);
    } catch (err) {
      setState('error');
      onError?.(err?.message || 'Download failed. Please try again.');
      setTimeout(() => setState('idle'), 2500);
    }
  };

  const baseCls =
    variant === 'secondary'
      ? 'border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 text-slate-700 dark:text-slate-200 hover:bg-slate-50 dark:hover:bg-slate-700'
      : 'ascen-gradient text-white shadow-soft hover:opacity-95';

  return (
    <button
      type="button"
      onClick={handleClick}
      disabled={!url || state === 'downloading'}
      aria-label={`${label} ${filename}`}
      className={`inline-flex shrink-0 items-center gap-1.5 rounded-xl px-3 py-1.5 text-xs font-semibold disabled:opacity-60 transition-all ${baseCls} ${className}`}
    >
      {state === 'downloading' ? (
        <>
          <Loader2 className="h-3.5 w-3.5 animate-spin" />
          <span>Saving...</span>
        </>
      ) : state === 'done' ? (
        <>
          <Check className="h-3.5 w-3.5" />
          <span>Downloaded</span>
        </>
      ) : (
        <>
          <Download className="h-3.5 w-3.5" />
          <span>{label}</span>
        </>
      )}
    </button>
  );
}
