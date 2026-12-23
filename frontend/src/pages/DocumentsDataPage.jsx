import { useCallback, useEffect, useRef, useState } from 'react';
import {
  BarChart3,
  CheckCircle2,
  FileText,
  GitCompare,
  Loader2,
  Search,
  Sparkles,
  Table2,
  Upload,
} from 'lucide-react';
import { api } from '../services/api';

function SimpleSvgChart({ chart }) {
  const series = chart?.series || [];
  if (!series.length) {
    return (
      <div className="p-6 text-center text-xs text-slate-400">
        No chart points generated for the selected columns.
      </div>
    );
  }
  const maxVal = Math.max(...series.map((s) => Number(s.value) || 0), 1);
  if (chart.chart_type === 'line') {
    const w = 520;
    const h = 160;
    const pad = 24;
    const step = series.length > 1 ? (w - pad * 2) / (series.length - 1) : 0;
    const pts = series
      .map((s, i) => {
        const x = pad + i * step;
        const y = h - pad - ((Number(s.value) || 0) / maxVal) * (h - pad * 2);
        return `${x},${y}`;
      })
      .join(' ');
    return (
      <div className="space-y-1">
        <svg viewBox={`0 0 ${w} ${h}`} className="w-full h-44 bg-slate-950/90 rounded-xl p-2">
          <polyline fill="none" stroke="#38bdf8" strokeWidth="2.5" points={pts} />
          {series.map((s, i) => {
            const x = pad + i * step;
            const y = h - pad - ((Number(s.value) || 0) / maxVal) * (h - pad * 2);
            return (
              <circle key={i} cx={x} cy={y} r="3.5" fill="#a78bfa">
                <title>{`${s.label}: ${s.value}`}</title>
              </circle>
            );
          })}
        </svg>
        <div className="flex justify-between text-[10px] text-slate-400 font-mono px-1">
          <span>{series[0]?.label}</span>
          <span>{series[series.length - 1]?.label}</span>
        </div>
      </div>
    );
  }

  return (
    <div className="space-y-1.5 rounded-xl bg-slate-950/90 p-3 text-xs">
      {series.map((s, i) => {
        const pct = Math.max(2, Math.round(((Number(s.value) || 0) / maxVal) * 100));
        return (
          <div key={i} className="flex items-center gap-2">
            <span className="w-28 truncate text-right text-[11px] text-slate-300 font-mono">
              {s.label}
            </span>
            <div className="flex-1 h-4 rounded bg-slate-800 overflow-hidden">
              <div
                className="h-full ascen-gradient rounded transition-all"
                style={{ width: `${pct}%` }}
              />
            </div>
            <span className="w-16 text-[11px] text-sky-300 font-mono">{s.value}</span>
          </div>
        );
      })}
    </div>
  );
}

export default function DocumentsDataPage() {
  const [tab, setTab] = useState('docs'); // docs | data
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [uploading, setUploading] = useState(false);

  // Documents state
  const [docs, setDocs] = useState([]);
  const [selectedDocIds, setSelectedDocIds] = useState([]);
  const [docInfo, setDocInfo] = useState(null);
  const [docQuestion, setDocQuestion] = useState('');
  const [docResult, setDocResult] = useState(null);
  const [docBusy, setDocBusy] = useState(false);

  // Data state
  const [datasets, setDatasets] = useState([]);
  const [activeDatasetId, setActiveDatasetId] = useState('');
  const [compareDatasetId, setCompareDatasetId] = useState('');
  const [profile, setProfile] = useState(null);
  const [chartType, setChartType] = useState('bar');
  const [xCol, setXCol] = useState('');
  const [yCol, setYCol] = useState('');
  const [chartData, setChartData] = useState(null);
  const [cleanResult, setCleanResult] = useState(null);
  const [compareResult, setCompareResult] = useState(null);
  const [dataQuestion, setDataQuestion] = useState('');
  const [dataAnswer, setDataAnswer] = useState(null);
  const [dataBusy, setDataBusy] = useState(false);

  const fileInputRef = useRef(null);

  const refreshLists = useCallback(async () => {
    try {
      const [dRes, dsRes] = await Promise.all([
        api.listDocuments().catch(() => ({ documents: [] })),
        api.listDatasets().catch(() => ({ datasets: [] })),
      ]);
      setDocs(dRes.documents || []);
      setDatasets(dsRes.datasets || []);
    } catch {
      // handled per action
    }
  }, []);

  useEffect(() => {
    refreshLists();
  }, [refreshLists]);

  const handleUpload = async (e) => {
    const file = e.target.files?.[0];
    e.target.value = '';
    if (!file) return;
    setUploading(true);
    setError('');
    setNotice('');
    try {
      const rec = await api.uploadFile(file);
      setNotice(`Uploaded ${rec.original_name}.`);
      await refreshLists();
      if (tab === 'data' || /\.(csv|xlsx|json)$/i.test(rec.original_name)) {
        setActiveDatasetId(rec.id);
      } else {
        setSelectedDocIds([rec.id]);
      }
    } catch (err) {
      setError(err?.message || 'File upload failed.');
    } finally {
      setUploading(false);
    }
  };

  const toggleDocSelect = async (id) => {
    setSelectedDocIds((prev) =>
      prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id].slice(0, 5)
    );
    try {
      const info = await api.getDocumentInfo(id);
      setDocInfo(info);
    } catch {
      // ignore
    }
  };

  const handleSummarize = async () => {
    const target = selectedDocIds[0];
    if (!target) return;
    setDocBusy(true);
    setError('');
    try {
      const res = await api.summarizeDocument(target, { max_words: 250 });
      setDocResult({ kind: 'summary', ...res });
    } catch (err) {
      setError(err?.message || 'Could not summarize document.');
    } finally {
      setDocBusy(false);
    }
  };

  const handleAskDocs = async (e) => {
    e?.preventDefault();
    if (!selectedDocIds.length || !docQuestion.trim()) return;
    setDocBusy(true);
    setError('');
    try {
      const res = await api.askDocuments({
        file_ids: selectedDocIds,
        question: docQuestion.trim(),
      });
      setDocResult({ kind: 'qa', ...res });
    } catch (err) {
      setError(err?.message || 'Document question failed.');
    } finally {
      setDocBusy(false);
    }
  };

  const handleCompareDocs = async () => {
    if (selectedDocIds.length < 2) {
      setError('Select at least 2 documents to compare.');
      return;
    }
    setDocBusy(true);
    setError('');
    try {
      const res = await api.compareDocuments({ file_ids: selectedDocIds });
      setDocResult({ kind: 'compare', ...res });
    } catch (err) {
      setError(err?.message || 'Document comparison failed.');
    } finally {
      setDocBusy(false);
    }
  };

  const handleExtract = async () => {
    const target = selectedDocIds[0];
    if (!target) return;
    setDocBusy(true);
    setError('');
    try {
      const res = await api.extractDocumentStructure(target, { include_ai_summary: false });
      setDocResult({ kind: 'extract', ...res });
    } catch (err) {
      setError(err?.message || 'Extraction failed.');
    } finally {
      setDocBusy(false);
    }
  };

  const handleProfile = async (id = activeDatasetId) => {
    if (!id) return;
    setDataBusy(true);
    setError('');
    setCompareResult(null);
    setCleanResult(null);
    try {
      const res = await api.profileDataset(id);
      setProfile(res);
      if (res.columns?.length) {
        setXCol(res.columns[0].name);
        const numCol = res.columns.find((c) => c.type === 'number');
        setYCol(numCol?.name || '');
      }
    } catch (err) {
      setError(err?.message || 'Could not profile dataset.');
    } finally {
      setDataBusy(false);
    }
  };

  const handleChart = async () => {
    if (!activeDatasetId || !xCol) return;
    setDataBusy(true);
    setError('');
    try {
      const res = await api.chartDataset(activeDatasetId, {
        chart_type: chartType,
        x_column: xCol,
        y_column: yCol || null,
      });
      setChartData(res);
    } catch (err) {
      setError(err?.message || 'Could not generate chart.');
    } finally {
      setDataBusy(false);
    }
  };

  const handleCleanPreview = async () => {
    if (!activeDatasetId) return;
    setDataBusy(true);
    setError('');
    try {
      const res = await api.cleanDatasetPreview(activeDatasetId, {
        operations: ['trim_whitespace', 'drop_duplicates'],
      });
      setCleanResult(res);
    } catch (err) {
      setError(err?.message || 'Cleaning preview failed.');
    } finally {
      setDataBusy(false);
    }
  };

  const handleCompareDatasets = async () => {
    if (!activeDatasetId || !compareDatasetId) return;
    setDataBusy(true);
    setError('');
    try {
      const res = await api.compareDatasets(activeDatasetId, compareDatasetId);
      setCompareResult(res);
    } catch (err) {
      setError(err?.message || 'Dataset comparison failed.');
    } finally {
      setDataBusy(false);
    }
  };

  const handleAskDataset = async (e) => {
    e?.preventDefault();
    if (!activeDatasetId || !dataQuestion.trim()) return;
    setDataBusy(true);
    setError('');
    try {
      const res = await api.askDataset(activeDatasetId, dataQuestion.trim());
      setDataAnswer(res);
    } catch (err) {
      setError(err?.message || 'Dataset question failed.');
    } finally {
      setDataBusy(false);
    }
  };

  return (
    <div className="h-full overflow-y-auto px-4 py-6 sm:px-8">
      <div className="mx-auto max-w-6xl space-y-5">
        <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3">
          <div>
            <h1 className="text-2xl font-bold tracking-tight text-slate-900 dark:text-white">
              Documents &amp; Data Intelligence
            </h1>
            <p className="text-sm text-slate-500 dark:text-slate-400">
              Source-aware PDF/DOCX/TXT research and safe CSV/XLSX/JSON analysis (zero host code execution).
            </p>
          </div>
          <div className="flex items-center gap-2">
            <input
              ref={fileInputRef}
              type="file"
              accept=".pdf,.docx,.txt,.md,.csv,.xlsx,.json"
              onChange={handleUpload}
              className="hidden"
            />
            <button
              type="button"
              disabled={uploading}
              onClick={() => fileInputRef.current?.click()}
              className="inline-flex items-center gap-2 rounded-xl ascen-gradient px-4 py-2 text-xs font-semibold text-white shadow-soft disabled:opacity-60"
            >
              {uploading ? <Loader2 className="h-4 w-4 animate-spin" /> : <Upload className="h-4 w-4" />}
              Upload Document / Dataset
            </button>
          </div>
        </div>

        <div className="flex gap-2 border-b border-slate-200 dark:border-slate-800">
          <button
            type="button"
            onClick={() => setTab('docs')}
            className={`inline-flex items-center gap-1.5 border-b-2 px-4 py-2 text-sm font-medium ${
              tab === 'docs'
                ? 'border-violet-600 text-violet-700 dark:text-violet-300'
                : 'border-transparent text-slate-500 hover:text-slate-800 dark:hover:text-slate-200'
            }`}
          >
            <FileText className="h-4 w-4" /> Documents &amp; Research ({docs.length})
          </button>
          <button
            type="button"
            onClick={() => setTab('data')}
            className={`inline-flex items-center gap-1.5 border-b-2 px-4 py-2 text-sm font-medium ${
              tab === 'data'
                ? 'border-violet-600 text-violet-700 dark:text-violet-300'
                : 'border-transparent text-slate-500 hover:text-slate-800 dark:hover:text-slate-200'
            }`}
          >
            <Table2 className="h-4 w-4" /> Data Analysis ({datasets.length})
          </button>
        </div>

        {error && (
          <div role="alert" className="rounded-xl border border-rose-200 bg-rose-50 dark:bg-rose-950/30 dark:border-rose-800 px-4 py-2.5 text-xs text-rose-700 dark:text-rose-300">
            {error}
          </div>
        )}
        {notice && (
          <div role="status" className="rounded-xl border border-emerald-200 bg-emerald-50 dark:bg-emerald-950/30 dark:border-emerald-800 px-4 py-2.5 text-xs text-emerald-700 dark:text-emerald-300">
            {notice}
          </div>
        )}

        {tab === 'docs' && (
          <div className="grid grid-cols-1 lg:grid-cols-3 gap-5">
            <div className="space-y-2 rounded-2xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-4">
              <div className="text-xs font-semibold text-slate-700 dark:text-slate-200">
                Select Document(s) ({selectedDocIds.length})
              </div>
              {docs.length === 0 ? (
                <div className="py-6 text-center text-xs text-slate-400">
                  No documents uploaded yet. Upload a PDF, DOCX, TXT, or MD file above.
                </div>
              ) : (
                <div className="space-y-1.5 max-h-96 overflow-y-auto">
                  {docs.map((d) => {
                    const checked = selectedDocIds.includes(d.id);
                    return (
                      <label
                        key={d.id}
                        className={`flex items-start gap-2 rounded-xl border p-2.5 text-xs cursor-pointer ${
                          checked
                            ? 'border-violet-400 bg-violet-50/50 dark:bg-violet-950/30'
                            : 'border-slate-200 dark:border-slate-800 hover:bg-slate-50 dark:hover:bg-slate-800/50'
                        }`}
                      >
                        <input
                          type="checkbox"
                          checked={checked}
                          onChange={() => toggleDocSelect(d.id)}
                          className="mt-0.5"
                        />
                        <div className="min-w-0">
                          <div className="font-medium truncate text-slate-800 dark:text-slate-100">
                            {d.original_name}
                          </div>
                          <div className="text-[10px] text-slate-500">
                            {d.page_count} page(s) · {d.word_count} words
                          </div>
                        </div>
                      </label>
                    );
                  })}
                </div>
              )}
            </div>

            <div className="lg:col-span-2 space-y-4">
              <div className="flex flex-wrap gap-2">
                <button
                  type="button"
                  disabled={!selectedDocIds.length || docBusy}
                  onClick={handleSummarize}
                  className="inline-flex items-center gap-1.5 rounded-xl bg-sky-600 hover:bg-sky-700 px-3 py-1.5 text-xs font-semibold text-white disabled:opacity-50"
                >
                  <Sparkles className="h-3.5 w-3.5" /> Summarize
                </button>
                <button
                  type="button"
                  disabled={selectedDocIds.length < 2 || docBusy}
                  onClick={handleCompareDocs}
                  className="inline-flex items-center gap-1.5 rounded-xl border border-slate-200 dark:border-slate-700 px-3 py-1.5 text-xs font-medium text-slate-700 dark:text-slate-200 disabled:opacity-50"
                >
                  <GitCompare className="h-3.5 w-3.5" /> Compare Selected
                </button>
                <button
                  type="button"
                  disabled={!selectedDocIds.length || docBusy}
                  onClick={handleExtract}
                  className="inline-flex items-center gap-1.5 rounded-xl border border-slate-200 dark:border-slate-700 px-3 py-1.5 text-xs font-medium text-slate-700 dark:text-slate-200 disabled:opacity-50"
                >
                  <Search className="h-3.5 w-3.5" /> Extract Keywords &amp; Entities
                </button>
              </div>

              <form onSubmit={handleAskDocs} className="flex gap-2">
                <input
                  type="text"
                  value={docQuestion}
                  onChange={(e) => setDocQuestion(e.target.value)}
                  placeholder="Ask a question across the selected document(s)..."
                  className="flex-1 rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-3.5 py-2 text-xs focus:outline-none focus:border-violet-400"
                />
                <button
                  type="submit"
                  disabled={!selectedDocIds.length || !docQuestion.trim() || docBusy}
                  className="rounded-xl ascen-gradient px-4 py-2 text-xs font-semibold text-white disabled:opacity-50"
                >
                  {docBusy ? <Loader2 className="h-4 w-4 animate-spin" /> : 'Ask'}
                </button>
              </form>

              {docInfo && (
                <div className="rounded-2xl border border-slate-200 dark:border-slate-800 bg-slate-50/60 dark:bg-slate-900/60 p-3.5 text-xs space-y-2">
                  <div className="font-semibold text-slate-800 dark:text-slate-100">
                    {docInfo.original_name} — {docInfo.page_count} page(s), {docInfo.chunk_count} chunks
                  </div>
                  {docInfo.keywords?.length > 0 && (
                    <div className="flex flex-wrap gap-1">
                      {docInfo.keywords.slice(0, 10).map((k) => (
                        <span key={k.term} className="rounded bg-white dark:bg-slate-800 border border-slate-200 dark:border-slate-700 px-1.5 py-0.5 text-[10px]">
                          {k.term} ({k.count})
                        </span>
                      ))}
                    </div>
                  )}
                </div>
              )}

              {docResult && (
                <div className="rounded-2xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 space-y-3 text-xs">
                  {docResult.kind === 'qa' && (
                    <div className="flex items-center gap-2">
                      <span
                        className={`inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[10px] font-semibold ${
                          docResult.supported
                            ? 'bg-emerald-100 text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300'
                            : 'bg-amber-100 text-amber-800 dark:bg-amber-950/60 dark:text-amber-300'
                        }`}
                      >
                        <CheckCircle2 className="h-3 w-3" />
                        {docResult.supported ? 'Supported by documents' : 'Limited / unsupported'}
                      </span>
                    </div>
                  )}
                  <div className="whitespace-pre-wrap leading-relaxed text-slate-800 dark:text-slate-100">
                    {docResult.summary || docResult.answer || docResult.comparison || docResult.structured_extraction || ''}
                  </div>
                  {docResult.keywords && (
                    <div className="space-y-1">
                      <div className="font-semibold text-slate-600 dark:text-slate-300">Extracted Keywords</div>
                      <div className="flex flex-wrap gap-1">
                        {docResult.keywords.map((k) => (
                          <span key={k.term} className="rounded bg-sky-50 dark:bg-slate-800 px-2 py-0.5 text-[10px]">
                            {k.term} ({k.count})
                          </span>
                        ))}
                      </div>
                    </div>
                  )}
                  {docResult.sources?.length > 0 && (
                    <div className="border-t border-slate-100 dark:border-slate-800 pt-2 space-y-1">
                      <div className="font-semibold text-slate-500 text-[10px] uppercase">Source References</div>
                      <div className="flex flex-wrap gap-1.5">
                        {docResult.sources.map((s, i) => (
                          <span key={i} className="rounded bg-slate-100 dark:bg-slate-800 px-2 py-0.5 text-[10px] font-mono">
                            {s.source_name}{s.page ? ` p.${s.page}` : ''} #{s.chunk_index}
                          </span>
                        ))}
                      </div>
                    </div>
                  )}
                </div>
              )}
            </div>
          </div>
        )}

        {tab === 'data' && (
          <div className="space-y-4">
            <div className="flex flex-wrap items-center gap-2 rounded-2xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-4">
              <select
                value={activeDatasetId}
                onChange={(e) => setActiveDatasetId(e.target.value)}
                className="rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 px-3 py-2 text-xs"
              >
                <option value="">Select dataset (CSV / XLSX / JSON)...</option>
                {datasets.map((ds) => (
                  <option key={ds.id} value={ds.id}>
                    {ds.original_name} ({ds.format})
                  </option>
                ))}
              </select>
              <button
                type="button"
                disabled={!activeDatasetId || dataBusy}
                onClick={() => handleProfile()}
                className="rounded-xl ascen-gradient px-3.5 py-2 text-xs font-semibold text-white disabled:opacity-50"
              >
                Profile Dataset
              </button>
              <button
                type="button"
                disabled={!activeDatasetId || dataBusy}
                onClick={handleCleanPreview}
                className="rounded-xl border border-slate-200 dark:border-slate-700 px-3 py-2 text-xs font-medium disabled:opacity-50"
              >
                Cleaning Preview
              </button>
              <select
                value={compareDatasetId}
                onChange={(e) => setCompareDatasetId(e.target.value)}
                className="rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 px-3 py-2 text-xs"
              >
                <option value="">Compare with…</option>
                {datasets.filter((d) => d.id !== activeDatasetId).map((ds) => (
                  <option key={ds.id} value={ds.id}>
                    {ds.original_name}
                  </option>
                ))}
              </select>
              <button
                type="button"
                disabled={!activeDatasetId || !compareDatasetId || dataBusy}
                onClick={handleCompareDatasets}
                className="rounded-xl border border-slate-200 dark:border-slate-700 px-3 py-2 text-xs font-medium disabled:opacity-50"
              >
                Compare
              </button>
            </div>

            {profile && (
              <div className="space-y-4">
                <div className="grid grid-cols-2 sm:grid-cols-4 gap-3 text-xs">
                  <div className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-3">
                    <div className="text-slate-400">Rows</div>
                    <div className="text-lg font-bold">{profile.row_count}</div>
                  </div>
                  <div className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-3">
                    <div className="text-slate-400">Columns</div>
                    <div className="text-lg font-bold">{profile.column_count}</div>
                  </div>
                  <div className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-3">
                    <div className="text-slate-400">Duplicates</div>
                    <div className="text-lg font-bold">{profile.duplicate_rows}</div>
                  </div>
                  <div className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-3">
                    <div className="text-slate-400">Cleaning Tips</div>
                    <div className="text-lg font-bold">{profile.cleaning_suggestions?.length || 0}</div>
                  </div>
                </div>

                {/* Chart builder */}
                <div className="rounded-2xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 space-y-3">
                  <div className="flex flex-wrap items-center gap-2 text-xs">
                    <BarChart3 className="h-4 w-4 text-violet-600" />
                    <select value={chartType} onChange={(e) => setChartType(e.target.value)} className="rounded-lg border border-slate-200 dark:border-slate-700 bg-transparent px-2 py-1">
                      <option value="bar">Bar</option>
                      <option value="histogram">Histogram</option>
                      <option value="line">Line</option>
                    </select>
                    <select value={xCol} onChange={(e) => setXCol(e.target.value)} className="rounded-lg border border-slate-200 dark:border-slate-700 bg-transparent px-2 py-1">
                      {(profile.columns || []).map((c) => <option key={c.name} value={c.name}>{c.name}</option>)}
                    </select>
                    <select value={yCol} onChange={(e) => setYCol(e.target.value)} className="rounded-lg border border-slate-200 dark:border-slate-700 bg-transparent px-2 py-1">
                      <option value="">Count</option>
                      {(profile.columns || []).filter((c) => c.type === 'number').map((c) => <option key={c.name} value={c.name}>{c.name}</option>)}
                    </select>
                    <button type="button" onClick={handleChart} className="rounded-lg bg-sky-600 hover:bg-sky-700 px-3 py-1 font-semibold text-white">
                      Build Chart
                    </button>
                  </div>
                  {chartData && <SimpleSvgChart chart={chartData} />}
                </div>

                {/* Dataset Q&A */}
                <form onSubmit={handleAskDataset} className="flex gap-2">
                  <input
                    type="text"
                    value={dataQuestion}
                    onChange={(e) => setDataQuestion(e.target.value)}
                    placeholder="Ask a natural-language question about this dataset..."
                    className="flex-1 rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-3.5 py-2 text-xs"
                  />
                  <button type="submit" disabled={!dataQuestion.trim() || dataBusy} className="rounded-xl ascen-gradient px-4 py-2 text-xs font-semibold text-white disabled:opacity-50">
                    Ask Data
                  </button>
                </form>
                {dataAnswer && (
                  <div className="rounded-xl border border-sky-200 dark:border-sky-800/60 bg-sky-50/50 dark:bg-slate-900 p-3 text-xs whitespace-pre-wrap">
                    {dataAnswer.answer}
                  </div>
                )}

                {/* Column summary table */}
                <div className="overflow-x-auto rounded-2xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900">
                  <table className="min-w-full text-xs">
                    <thead className="bg-slate-50 dark:bg-slate-800/70 text-left">
                      <tr>
                        <th className="px-3 py-2">Column</th>
                        <th className="px-3 py-2">Type</th>
                        <th className="px-3 py-2">Missing</th>
                        <th className="px-3 py-2">Unique</th>
                        <th className="px-3 py-2">Stats</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
                      {(profile.columns || []).map((c) => (
                        <tr key={c.name}>
                          <td className="px-3 py-2 font-mono font-medium">{c.name}</td>
                          <td className="px-3 py-2">{c.type}</td>
                          <td className="px-3 py-2">{c.missing_count} ({c.missing_pct}%)</td>
                          <td className="px-3 py-2">{c.unique_count}</td>
                          <td className="px-3 py-2 font-mono text-[11px] text-slate-500">
                            {c.stats ? `min=${c.stats.min} avg=${c.stats.mean} max=${c.stats.max}` : '—'}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            )}

            {cleanResult && (
              <div className="rounded-2xl border border-emerald-200 dark:border-emerald-800/60 bg-emerald-50/50 dark:bg-emerald-950/20 p-4 text-xs space-y-2">
                <div className="font-semibold">
                  Non-destructive Cleaning Preview: {cleanResult.rows_before} → {cleanResult.rows_after} row(s)
                </div>
                <div className="text-[11px] text-slate-600 dark:text-slate-300">
                  Applied in preview only: {(cleanResult.operations_applied || []).join(', ')}. Original file unchanged.
                </div>
              </div>
            )}

            {compareResult && (
              <div className="rounded-2xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 text-xs space-y-2">
                <div className="font-semibold">
                  Comparison: {compareResult.dataset_a.filename} ({compareResult.dataset_a.row_count} rows) vs {compareResult.dataset_b.filename} ({compareResult.dataset_b.row_count} rows)
                </div>
                <div>Common columns: {(compareResult.common_columns || []).join(', ') || 'none'}</div>
                {compareResult.numeric_mean_deltas?.length > 0 && (
                  <div className="font-mono text-[11px]">
                    {compareResult.numeric_mean_deltas.map((d) => `${d.column}: Δmean=${d.mean_delta}`).join(' · ')}
                  </div>
                )}
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
