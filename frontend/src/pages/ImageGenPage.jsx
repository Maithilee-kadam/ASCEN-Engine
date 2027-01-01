import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle,
  Check,
  Copy,
  Download,
  Image as ImageIcon,
  Layers,
  Loader2,
  Maximize2,
  RefreshCw,
  Sparkles,
  Trash2,
  Upload,
  Wand2,
  X,
} from 'lucide-react';
import { api, buildFileUrl } from '../services/api';

const SIZE_PRESETS = [
  { id: '512x512', label: '512 × 512', sub: 'Square (Fast)', width: 512, height: 512 },
  { id: '768x768', label: '768 × 768', sub: 'Square (HD)', width: 768, height: 768 },
  { id: '1024x768', label: '1024 × 768', sub: 'Landscape', width: 1024, height: 768 },
  { id: '768x1024', label: '768 × 1024', sub: 'Portrait', width: 768, height: 1024 },
  { id: '1024x1024', label: '1024 × 1024', sub: 'High Res', width: 1024, height: 1024 },
];

const STYLE_CHIPS = [
  'photorealistic',
  'minimalist vector illustration',
  '3D render',
  'cyberpunk neon',
  'watercolor painting',
  'flat app logo',
];

const EXAMPLE_PROMPTS = [
  'Minimalist mountain sunrise over a calm lake, vector illustration, clean pastel sky',
  'Modern glowing glass AI workspace desk setup at night, photorealistic lighting',
  'Cute orange astronaut cat floating among colorful nebulae, 3D Pixar style render',
  'Clean futuristic fintech mobile app dashboard icon on dark gradient background',
];

const DEFAULT_TREND_PRESETS = [
  { id: 'bollywood_90s', label: '1990s Bollywood', description: 'Glamorous classic Hindi cinema portrait' },
  { id: 'vintage_90s', label: '1990s Vintage Portrait', description: 'Soft analog 90s studio portrait' },
  { id: 'y2k_fashion', label: 'Y2K Fashion', description: 'Early-2000s glossy editorial style' },
  { id: 'retro_film', label: 'Retro Film Photography', description: '35mm Kodak Portra film grain' },
  { id: 'cinematic_portrait', label: 'Cinematic Portrait', description: 'Movie-still moody lighting' },
  { id: 'vintage_magazine', label: 'Vintage Magazine Cover', description: 'Retro fashion editorial look' },
  { id: 'anime_transform', label: 'Anime Transformation', description: 'Hand-painted anime illustration' },
  { id: 'professional_portrait', label: 'Professional Portrait', description: 'Clean modern corporate headshot' },
  { id: 'custom', label: 'Custom Prompt', description: 'Use your own instructions freely' },
];

const ACCEPTED_REF_TYPES = ['image/png', 'image/jpeg', 'image/webp', 'image/gif'];

function formatBytes(bytes) {
  if (!bytes || bytes < 1024) return `${bytes || 0} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

export default function ImageGenPage({
  initialPromptPayload = null,
  onConsumeInitialPrompt = null,
} = {}) {
  const [mode, setMode] = useState('regular'); // 'regular' | 'transform'
  const [prompt, setPrompt] = useState('');
  const [sizeId, setSizeId] = useState('768x768');
  const [generating, setGenerating] = useState(false);
  const [elapsedSec, setElapsedSec] = useState(0);
  const [error, setError] = useState('');
  const [activeImage, setActiveImage] = useState(null);
  const [gallery, setGallery] = useState([]);
  const [loadingGallery, setLoadingGallery] = useState(true);
  const [deletingId, setDeletingId] = useState(null);
  const [copiedPrompt, setCopiedPrompt] = useState(false);
  const [lightboxOpen, setLightboxOpen] = useState(false);

  // Mode 2: Reference Photo Transformation state
  const [presets, setPresets] = useState(DEFAULT_TREND_PRESETS);
  const [selectedPresetId, setSelectedPresetId] = useState('bollywood_90s');
  const [transformPrompt, setTransformPrompt] = useState('');
  const [referencePhoto, setReferencePhoto] = useState(null);
  const [uploadingRef, setUploadingRef] = useState(false);
  const [strength] = useState(0.55);
  const [enhancePrompt] = useState(true);
  const [allowCommunity] = useState(false);
  const fileInputRef = useRef(null);
  const timerRef = useRef(null);

  const selectedSize = useMemo(
    () => SIZE_PRESETS.find((s) => s.id === sizeId) || SIZE_PRESETS[1],
    [sizeId]
  );

  const loadGallery = useCallback(async () => {
    setLoadingGallery(true);
    try {
      const files = await api.listFiles();
      const images = (Array.isArray(files) ? files : []).filter(
        (f) => f.category === 'generated' && (f.mime_type || '').startsWith('image/')
      );
      setGallery(images);
      setActiveImage((cur) => {
        if (cur) return cur;
        if (images.length > 0) {
          const first = images[0];
          return {
            file_id: first.id,
            filename: first.original_name,
            download_url: first.download_url,
            mime_type: first.mime_type,
            size_bytes: first.size_bytes,
            prompt: first.extracted_preview || '',
            created_at: first.created_at,
          };
        }
        return null;
      });
    } catch {
      // Keep gallery empty silently on initial error
    } finally {
      setLoadingGallery(false);
    }
  }, []);

  useEffect(() => {
    loadGallery();
    api
      .getImagePresets()
      .then((res) => {
        const list = res?.data?.presets;
        if (Array.isArray(list) && list.length > 0) {
          setPresets(list);
        }
      })
      .catch(() => {
        // Keep safe built-in defaults if offline/old backend
      });
  }, [loadGallery]);

  useEffect(() => {
    if (initialPromptPayload?.text) {
      setMode('regular');
      setPrompt(initialPromptPayload.text);
      onConsumeInitialPrompt?.();
    }
  }, [initialPromptPayload, onConsumeInitialPrompt]);

  useEffect(() => {
    if (!generating) {
      if (timerRef.current) {
        window.clearInterval(timerRef.current);
        timerRef.current = null;
      }
      return undefined;
    }
    setElapsedSec(0);
    timerRef.current = window.setInterval(() => {
      setElapsedSec((n) => n + 1);
    }, 1000);
    return () => {
      if (timerRef.current) {
        window.clearInterval(timerRef.current);
        timerRef.current = null;
      }
    };
  }, [generating]);

  const handleGenerate = useCallback(
    async (overridePrompt = null) => {
      const finalPrompt = (overridePrompt !== null ? overridePrompt : prompt).trim();
      if (finalPrompt.length < 3) {
        setError('Please enter at least 3 characters describing your image.');
        return;
      }
      setError('');
      setGenerating(true);
      try {
        const res = await api.generateImage({
          prompt: finalPrompt,
          width: selectedSize.width,
          height: selectedSize.height,
        });
        const data = res?.data || {};
        const nextImg = {
          file_id: res.file_id || data.file_id,
          filename: data.filename || 'generated_image.png',
          download_url: res.url || data.download_url,
          mime_type: data.mime_type || 'image/jpeg',
          width: data.metadata?.width,
          height: data.metadata?.height,
          format: data.metadata?.format,
          size_bytes: data.metadata?.size_bytes,
          prompt: finalPrompt,
          created_at: new Date().toISOString(),
        };
        setActiveImage(nextImg);
        if (overridePrompt !== null) setPrompt(finalPrompt);
        loadGallery();
      } catch (err) {
        setError(
          err?.message ||
            'Could not generate the image right now. Free providers may be rate-limited—please try again in a few seconds.'
        );
      } finally {
        setGenerating(false);
      }
    },
    [loadGallery, prompt, selectedSize.height, selectedSize.width]
  );

  const handleReferenceUpload = useCallback(async (file) => {
    if (!file) return;
    if (!ACCEPTED_REF_TYPES.includes(file.type)) {
      setError('Please upload a PNG, JPG, WebP, or GIF photograph.');
      return;
    }
    if (file.size > 15 * 1024 * 1024) {
      setError('Reference photo must be 15 MB or smaller.');
      return;
    }
    setError('');
    setUploadingRef(true);
    try {
      const uploaded = await api.uploadFile(file);
      setReferencePhoto({
        id: uploaded.id,
        original_name: uploaded.original_name,
        download_url: uploaded.download_url,
        mime_type: uploaded.mime_type,
        size_bytes: uploaded.size_bytes,
      });
    } catch (err) {
      setError(err?.message || 'Could not upload reference photo.');
    } finally {
      setUploadingRef(false);
      if (fileInputRef.current) fileInputRef.current.value = '';
    }
  }, []);

  const handleTransform = useCallback(
    async (overrides = {}) => {
      const refId = overrides.reference_file_id || referencePhoto?.id;
      if (!refId) {
        setError('Please upload a reference photo first.');
        return;
      }
      const pText = overrides.prompt !== undefined ? overrides.prompt : transformPrompt.trim();
      const pId = overrides.preset_id || selectedPresetId;
      if (!pText && pId === 'custom') {
        setError('Please choose a trend preset or enter your transformation prompt.');
        return;
      }
      setError('');
      setGenerating(true);
      try {
        const res = await api.transformImage({
          reference_file_id: refId,
          prompt: pText,
          preset_id: pId,
          strength: overrides.strength ?? strength,
          enhance_prompt: overrides.enhance_prompt ?? enhancePrompt,
          allow_community_provider: allowCommunity,
          width: selectedSize.width,
          height: selectedSize.height,
        });
        const data = res?.data || {};
        setActiveImage({
          file_id: res.file_id || data.file_id,
          filename: data.filename || 'transformed_image.jpg',
          download_url: res.url || data.download_url,
          mime_type: data.mime_type || 'image/jpeg',
          width: data.metadata?.width,
          height: data.metadata?.height,
          format: data.metadata?.format,
          size_bytes: data.metadata?.size_bytes,
          prompt: data.enhanced_prompt || pText,
          user_prompt: pText,
          preset_id: data.preset_id || pId,
          strength: data.strength ?? strength,
          mode: 'photo_transform',
          reference_file_id: refId,
          provider: data.provider || data.metadata?.provider,
          model_id: data.model_id || data.metadata?.model_id,
          prompt_enhanced: Boolean(data.prompt_enhanced),
          created_at: new Date().toISOString(),
        });
        loadGallery();
      } catch (err) {
        setError(
          err?.message ||
            'Could not transform the reference photo right now. Please try again.'
        );
      } finally {
        setGenerating(false);
      }
    },
    [
      allowCommunity,
      enhancePrompt,
      loadGallery,
      referencePhoto,
      selectedPresetId,
      selectedSize.height,
      selectedSize.width,
      strength,
      transformPrompt,
    ]
  );

  const handleUseAsReference = useCallback((img) => {
    if (!img?.file_id) return;
    setMode('transform');
    setReferencePhoto({
      id: img.file_id,
      original_name: img.filename || 'previous_result.jpg',
      download_url: img.download_url,
      mime_type: img.mime_type || 'image/jpeg',
      size_bytes: img.size_bytes,
    });
    setTransformPrompt('');
    setSelectedPresetId('custom');
    setError('');
  }, []);

  const handleAppendStyle = (style) => {
    setPrompt((prev) => {
      const trimmed = prev.trim();
      if (!trimmed) return style;
      if (trimmed.toLowerCase().includes(style.toLowerCase())) return trimmed;
      return `${trimmed}, ${style}`;
    });
  };

  const handleCopyPrompt = async (text) => {
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      setCopiedPrompt(true);
      window.setTimeout(() => setCopiedPrompt(false), 1800);
    } catch {
      // Ignore clipboard failures
    }
  };

  const handleDelete = async (fileId, e) => {
    e?.stopPropagation();
    if (!fileId || deletingId === fileId) return;
    setDeletingId(fileId);
    try {
      await api.deleteFile(fileId);
      setGallery((prev) => {
        const next = prev.filter((item) => item.id !== fileId);
        setActiveImage((cur) => {
          if (cur?.file_id !== fileId) return cur;
          if (next.length === 0) return null;
          const first = next[0];
          return {
            file_id: first.id,
            filename: first.original_name,
            download_url: first.download_url,
            mime_type: first.mime_type,
            size_bytes: first.size_bytes,
            prompt: first.extracted_preview || '',
            created_at: first.created_at,
          };
        });
        return next;
      });
    } catch (err) {
      setError(err?.message || 'Failed to delete generated image.');
    } finally {
      setDeletingId(null);
    }
  };

  const selectGalleryItem = (item) => {
    setActiveImage({
      file_id: item.id,
      filename: item.original_name,
      download_url: item.download_url,
      mime_type: item.mime_type,
      size_bytes: item.size_bytes,
      prompt: item.extracted_preview || '',
      created_at: item.created_at,
    });
    setError('');
  };

  const activeUrl = activeImage?.download_url ? buildFileUrl(activeImage.download_url) : '';

  return (
    <div className="flex h-full flex-col overflow-hidden bg-slate-50/50 dark:bg-slate-950">
      {/* Header */}
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-950 px-5 py-3.5 shrink-0">
        <div className="flex items-center gap-3">
          <div className="flex h-9 w-9 items-center justify-center rounded-xl ascen-gradient text-white shadow-sm">
            <ImageIcon className="h-4 w-4" />
          </div>
          <div>
            <h1 className="text-base font-bold text-slate-900 dark:text-white leading-tight">
              Image Studio
            </h1>
            <p className="text-xs text-slate-500 dark:text-slate-400">
              Generate images using free providers with automatic failover
            </p>
          </div>
        </div>
        <div className="inline-flex items-center gap-1.5 rounded-full border border-emerald-200 dark:border-emerald-800/70 bg-emerald-50 dark:bg-emerald-950/40 px-3 py-1 text-[11px] font-medium text-emerald-700 dark:text-emerald-300">
          <span className="h-1.5 w-1.5 rounded-full bg-emerald-500" />
          {mode === 'transform'
            ? 'Free Tier · Cloudflare FLUX.2 (Private) → Opt-in AI Horde'
            : 'Free Tier · Cloudflare FLUX → Pollinations → AI Horde'}
        </div>
      </div>

      {/* Main layout */}
      <div className="flex flex-1 flex-col lg:flex-row overflow-y-auto lg:overflow-hidden min-h-0">
        {/* Left Controls */}
        <section className="w-full lg:w-[380px] xl:w-[420px] shrink-0 border-b lg:border-b-0 lg:border-r border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-950 p-5 space-y-5 overflow-y-auto">
          {/* Dual-Mode Selector */}
          <div
            role="tablist"
            aria-label="Image Studio Mode"
            className="grid grid-cols-2 gap-1.5 rounded-xl bg-slate-100 dark:bg-slate-900 p-1"
          >
            <button
              type="button"
              role="tab"
              aria-selected={mode === 'regular'}
              onClick={() => {
                setMode('regular');
                setError('');
              }}
              className={`inline-flex items-center justify-center gap-1.5 rounded-lg px-2.5 py-2 text-xs font-semibold transition-all ${
                mode === 'regular'
                  ? 'bg-white dark:bg-slate-800 text-violet-700 dark:text-violet-300 shadow-sm'
                  : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
              }`}
            >
              <Wand2 className="h-3.5 w-3.5" />
              Regular Generation
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={mode === 'transform'}
              onClick={() => {
                setMode('transform');
                setError('');
              }}
              className={`inline-flex items-center justify-center gap-1.5 rounded-lg px-2.5 py-2 text-xs font-semibold transition-all ${
                mode === 'transform'
                  ? 'bg-white dark:bg-slate-800 text-violet-700 dark:text-violet-300 shadow-sm'
                  : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
              }`}
            >
              <Layers className="h-3.5 w-3.5" />
              Photo Transformation
            </button>
          </div>

          {mode === 'regular' ? (
            <>
          <div className="space-y-2">
            <div className="flex items-center justify-between">
              <label
                htmlFor="image-gen-prompt"
                className="text-xs font-semibold uppercase tracking-wide text-slate-600 dark:text-slate-300"
              >
                Describe your image
              </label>
              <span className="text-[11px] text-slate-400">{prompt.length}/2000</span>
            </div>
            <textarea
              id="image-gen-prompt"
              value={prompt}
              maxLength={2000}
              rows={5}
              onChange={(e) => setPrompt(e.target.value)}
              onKeyDown={(e) => {
                if ((e.ctrlKey || e.metaKey) && e.key === 'Enter' && !generating) {
                  e.preventDefault();
                  handleGenerate();
                }
              }}
              placeholder="Example: A minimalist mountain sunrise over a calm lake, soft pastel sky, vector illustration"
              className="w-full resize-none rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-900 px-3.5 py-2.5 text-sm text-slate-900 dark:text-slate-100 placeholder:text-slate-400 focus:border-violet-500 focus:outline-none focus:ring-2 focus:ring-violet-500/20"
            />
            <div className="text-[11px] text-slate-400">
              Tip: Press <kbd className="rounded bg-slate-100 dark:bg-slate-800 px-1 py-0.5 text-[10px]">Ctrl+Enter</kbd> to generate.
            </div>
          </div>

          {/* Style pills */}
          <div className="space-y-2">
            <div className="text-xs font-semibold uppercase tracking-wide text-slate-600 dark:text-slate-300">
              Quick Styles
            </div>
            <div className="flex flex-wrap gap-1.5">
              {STYLE_CHIPS.map((style) => (
                <button
                  key={style}
                  type="button"
                  onClick={() => handleAppendStyle(style)}
                  className="rounded-lg border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-900 hover:border-violet-400 hover:bg-violet-50 dark:hover:bg-violet-950/40 px-2.5 py-1 text-[11px] font-medium text-slate-700 dark:text-slate-300 transition-colors"
                >
                  + {style}
                </button>
              ))}
            </div>
          </div>

          {/* Size selector */}
          <div className="space-y-2">
            <div className="text-xs font-semibold uppercase tracking-wide text-slate-600 dark:text-slate-300">
              Image Size
            </div>
            <div className="grid grid-cols-2 gap-2">
              {SIZE_PRESETS.map((preset) => {
                const isAct = preset.id === sizeId;
                return (
                  <button
                    key={preset.id}
                    type="button"
                    onClick={() => setSizeId(preset.id)}
                    className={`rounded-xl border px-3 py-2 text-left transition-all ${
                      isAct
                        ? 'border-violet-500 bg-violet-50 dark:bg-violet-950/40 text-violet-700 dark:text-violet-200 shadow-sm'
                        : 'border-slate-200 dark:border-slate-700 hover:bg-slate-50 dark:hover:bg-slate-900 text-slate-700 dark:text-slate-300'
                    }`}
                  >
                    <div className="text-xs font-semibold">{preset.label}</div>
                    <div className="text-[10px] opacity-75">{preset.sub}</div>
                  </button>
                );
              })}
            </div>
          </div>

          {error && (
            <div className="flex items-start gap-2 rounded-xl border border-rose-200 dark:border-rose-800/70 bg-rose-50 dark:bg-rose-950/40 p-3 text-xs text-rose-700 dark:text-rose-300">
              <AlertTriangle className="h-4 w-4 shrink-0 mt-0.5" />
              <span>{error}</span>
            </div>
          )}

          <button
            type="button"
            disabled={generating || prompt.trim().length < 3}
            onClick={() => handleGenerate()}
            className="w-full inline-flex items-center justify-center gap-2 rounded-xl ascen-gradient px-4 py-3 text-sm font-semibold text-white shadow-soft hover:opacity-95 disabled:opacity-50 transition-opacity"
          >
            {generating ? (
              <>
                <Loader2 className="h-4 w-4 animate-spin" />
                Generating… ({elapsedSec}s)
              </>
            ) : (
              <>
                <Wand2 className="h-4 w-4" />
                Generate Image
              </>
            )}
          </button>

          {/* Example prompts */}
          <div className="space-y-2 pt-1 border-t border-slate-100 dark:border-slate-800">
            <div className="text-xs font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
              Try an example
            </div>
            <div className="space-y-1.5">
              {EXAMPLE_PROMPTS.map((ex) => (
                <button
                  key={ex}
                  type="button"
                  onClick={() => setPrompt(ex)}
                  className="w-full rounded-lg border border-slate-200/80 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-900/60 hover:border-violet-300 dark:hover:border-violet-700 px-3 py-2 text-left text-[11px] text-slate-600 dark:text-slate-300 transition-colors"
                >
                  {ex}
                </button>
              ))}
            </div>
          </div>
            </>
          ) : (
            <div className="space-y-4">
              {/* Reference Photo Upload */}
              <div className="space-y-2">
                <div className="flex items-center justify-between">
                  <span className="text-xs font-semibold uppercase tracking-wide text-slate-600 dark:text-slate-300">
                    Reference Photo
                  </span>
                  {referencePhoto && (
                    <button
                      type="button"
                      onClick={() => setReferencePhoto(null)}
                      className="text-[11px] font-medium text-rose-600 dark:text-rose-400 hover:underline"
                    >
                      Remove
                    </button>
                  )}
                </div>
                <input
                  ref={fileInputRef}
                  type="file"
                  accept="image/png,image/jpeg,image/webp,image/gif"
                  className="hidden"
                  onChange={(e) => handleReferenceUpload(e.target.files?.[0])}
                />
                {referencePhoto ? (
                  <div className="flex items-center gap-3 rounded-xl border border-violet-200 dark:border-violet-800/70 bg-violet-50/40 dark:bg-violet-950/20 p-2.5">
                    <img
                      src={buildFileUrl(referencePhoto.download_url)}
                      alt={referencePhoto.original_name}
                      className="h-16 w-16 shrink-0 rounded-lg object-cover border border-slate-200 dark:border-slate-700"
                    />
                    <div className="min-w-0 flex-1">
                      <div className="truncate text-xs font-semibold text-slate-800 dark:text-slate-100">
                        {referencePhoto.original_name}
                      </div>
                      <div className="text-[11px] text-slate-500 dark:text-slate-400">
                        Original kept safe &amp; unchanged
                        {referencePhoto.size_bytes ? ` · ${formatBytes(referencePhoto.size_bytes)}` : ''}
                      </div>
                      <button
                        type="button"
                        onClick={() => fileInputRef.current?.click()}
                        className="mt-1 text-[11px] font-medium text-violet-600 dark:text-violet-300 hover:underline"
                      >
                        Replace photo
                      </button>
                    </div>
                  </div>
                ) : (
                  <button
                    type="button"
                    disabled={uploadingRef}
                    onClick={() => fileInputRef.current?.click()}
                    className="w-full flex flex-col items-center justify-center gap-2 rounded-xl border-2 border-dashed border-slate-300 dark:border-slate-700 bg-slate-50 dark:bg-slate-900/60 hover:border-violet-400 px-4 py-6 text-center transition-colors disabled:opacity-60"
                  >
                    {uploadingRef ? (
                      <Loader2 className="h-6 w-6 animate-spin text-violet-500" />
                    ) : (
                      <Upload className="h-6 w-6 text-violet-500" />
                    )}
                    <div className="text-xs font-semibold text-slate-700 dark:text-slate-200">
                      {uploadingRef ? 'Uploading photo…' : 'Upload Reference Photo'}
                    </div>
                    <div className="text-[11px] text-slate-400">
                      PNG, JPG, WebP, or GIF · Private to your account
                    </div>
                  </button>
                )}
              </div>

              {/* Trend Presets */}
              <div className="space-y-2">
                <div className="text-xs font-semibold uppercase tracking-wide text-slate-600 dark:text-slate-300">
                  Trend Preset
                </div>
                <div className="grid grid-cols-2 gap-1.5">
                  {presets.map((p) => {
                    const active = selectedPresetId === p.id;
                    return (
                      <button
                        key={p.id}
                        type="button"
                        onClick={() => setSelectedPresetId(p.id)}
                        title={p.description}
                        className={`rounded-lg border px-2.5 py-2 text-left transition-all ${
                          active
                            ? 'border-violet-500 bg-violet-50 dark:bg-violet-950/40 text-violet-700 dark:text-violet-200 shadow-sm'
                            : 'border-slate-200 dark:border-slate-700 hover:bg-slate-50 dark:hover:bg-slate-900 text-slate-700 dark:text-slate-300'
                        }`}
                      >
                        <div className="truncate text-[11px] font-semibold">{p.label}</div>
                      </button>
                    );
                  })}
                </div>
              </div>

              {/* Custom Prompt */}
              <div className="space-y-2">
                <div className="flex items-center justify-between">
                  <label
                    htmlFor="image-transform-prompt"
                    className="text-xs font-semibold uppercase tracking-wide text-slate-600 dark:text-slate-300"
                  >
                    Custom Instructions
                  </label>
                  <span className="text-[11px] text-slate-400">{transformPrompt.length}/2000</span>
                </div>
                <textarea
                  id="image-transform-prompt"
                  value={transformPrompt}
                  maxLength={2000}
                  rows={3}
                  onChange={(e) => setTransformPrompt(e.target.value)}
                  placeholder="Optional with preset — e.g., Transform my photo into a 1990s Bollywood actress portrait with warm golden lighting"
                  className="w-full resize-none rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-900 px-3.5 py-2.5 text-sm text-slate-900 dark:text-slate-100 placeholder:text-slate-400 focus:border-violet-500 focus:outline-none focus:ring-2 focus:ring-violet-500/20"
                />
              </div>

              {error && (
                <div className="flex items-start gap-2 rounded-xl border border-rose-200 dark:border-rose-800/70 bg-rose-50 dark:bg-rose-950/40 p-3 text-xs text-rose-700 dark:text-rose-300">
                  <AlertTriangle className="h-4 w-4 shrink-0 mt-0.5" />
                  <span>{error}</span>
                </div>
              )}

              <button
                type="button"
                disabled={generating || !referencePhoto || (selectedPresetId === 'custom' && !transformPrompt.trim())}
                onClick={() => handleTransform()}
                className="w-full inline-flex items-center justify-center gap-2 rounded-xl ascen-gradient px-4 py-3 text-sm font-semibold text-white shadow-soft hover:opacity-95 disabled:opacity-50 transition-opacity"
              >
                {generating ? (
                  <>
                    <Loader2 className="h-4 w-4 animate-spin" />
                    Transforming… ({elapsedSec}s)
                  </>
                ) : (
                  <>
                    <Layers className="h-4 w-4" />
                    Transform Photo
                  </>
                )}
              </button>
            </div>
          )}
        </section>

        {/* Right Preview + Gallery */}
        <section className="flex-1 flex flex-col min-w-0 overflow-y-auto p-5 space-y-5">
          {/* Active preview */}
          <div className="shrink-0 flex flex-col items-center justify-center rounded-2xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900/60 p-4 min-h-[300px]">
            {generating ? (
              <div className="flex flex-col items-center gap-3 text-center py-12">
                <div className="flex h-14 w-14 items-center justify-center rounded-2xl ascen-gradient text-white shadow-soft">
                  <Sparkles className="h-6 w-6 animate-pulse" />
                </div>
                <div className="text-sm font-semibold text-slate-800 dark:text-slate-100">
                  {mode === 'transform'
                    ? `Transforming your photo… (${elapsedSec}s)`
                    : `Creating your image… (${elapsedSec}s)`}
                </div>
                <p className="text-xs text-slate-500 dark:text-slate-400 max-w-sm">
                  {mode === 'transform'
                    ? 'Sending your EXIF-stripped reference photo to Cloudflare FLUX.2 Klein 4B (AI Horde backup only if you consented).'
                    : elapsedSec > 20
                    ? 'Primary free provider may be busy—automatically trying AI Horde backup if needed.'
                    : 'Using free Cloudflare FLUX (auto-fallback to Pollinations / AI Horde if rate-limited).'}
                </p>
              </div>
            ) : activeImage && activeUrl ? (
              <div className="w-full space-y-3">
                <div className="relative flex items-center justify-center rounded-xl bg-slate-100 dark:bg-slate-950 overflow-hidden">
                  <img
                    src={activeUrl}
                    alt={activeImage.prompt || activeImage.filename}
                    onClick={() => setLightboxOpen(true)}
                    className="max-h-[420px] w-auto object-contain cursor-zoom-in"
                  />
                  <button
                    type="button"
                    onClick={() => setLightboxOpen(true)}
                    title="View fullscreen"
                    className="absolute top-3 right-3 rounded-lg bg-slate-900/70 hover:bg-slate-900 p-2 text-white backdrop-blur-sm"
                  >
                    <Maximize2 className="h-4 w-4" />
                  </button>
                </div>
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="min-w-0 flex-1">
                    <div className="truncate text-xs font-medium text-slate-700 dark:text-slate-200">
                      {activeImage.prompt || activeImage.filename}
                    </div>
                    <div className="text-[11px] text-slate-400">
                      {activeImage.filename}
                      {activeImage.width && activeImage.height
                        ? ` · ${activeImage.width}×${activeImage.height}`
                        : ''}
                      {activeImage.size_bytes ? ` · ${formatBytes(activeImage.size_bytes)}` : ''}
                    </div>
                  </div>
                  <div className="flex items-center gap-1.5 shrink-0">
                    {activeImage.prompt && (
                      <>
                        <button
                          type="button"
                          onClick={() => handleCopyPrompt(activeImage.prompt)}
                          className="inline-flex items-center gap-1 rounded-lg border border-slate-200 dark:border-slate-700 px-2.5 py-1.5 text-xs font-medium text-slate-700 dark:text-slate-200 hover:bg-slate-50 dark:hover:bg-slate-800"
                        >
                          {copiedPrompt ? (
                            <Check className="h-3.5 w-3.5 text-emerald-500" />
                          ) : (
                            <Copy className="h-3.5 w-3.5" />
                          )}
                          {copiedPrompt ? 'Copied' : 'Prompt'}
                        </button>
                        <button
                          type="button"
                          onClick={() =>
                            activeImage.mode === 'photo_transform' && activeImage.reference_file_id
                              ? handleTransform({
                                  reference_file_id: activeImage.reference_file_id,
                                  prompt: activeImage.user_prompt ?? '',
                                  preset_id: activeImage.preset_id || selectedPresetId,
                                  strength: activeImage.strength ?? strength,
                                })
                              : handleGenerate(activeImage.prompt)
                          }
                          className="inline-flex items-center gap-1 rounded-lg border border-slate-200 dark:border-slate-700 px-2.5 py-1.5 text-xs font-medium text-slate-700 dark:text-slate-200 hover:bg-slate-50 dark:hover:bg-slate-800"
                        >
                          <RefreshCw className="h-3.5 w-3.5" />
                          Regenerate
                        </button>
                      </>
                    )}
                    <button
                      type="button"
                      onClick={() => handleUseAsReference(activeImage)}
                      title="Use this image as the reference photo to refine further"
                      className="inline-flex items-center gap-1 rounded-lg border border-violet-200 dark:border-violet-800 bg-violet-50 dark:bg-violet-950/40 px-2.5 py-1.5 text-xs font-medium text-violet-700 dark:text-violet-300 hover:bg-violet-100 dark:hover:bg-violet-900/50"
                    >
                      <Layers className="h-3.5 w-3.5" />
                      Refine
                    </button>
                    <a
                      href={activeUrl}
                      download={activeImage.filename}
                      className="inline-flex items-center gap-1 rounded-lg bg-violet-600 hover:bg-violet-700 px-3 py-1.5 text-xs font-semibold text-white"
                    >
                      <Download className="h-3.5 w-3.5" />
                      Download
                    </a>
                  </div>
                </div>
              </div>
            ) : (
              <div className="flex flex-col items-center gap-2 text-center py-12 text-slate-400">
                <ImageIcon className="h-10 w-10 opacity-50" />
                <div className="text-sm font-medium text-slate-600 dark:text-slate-300">
                  No image generated yet
                </div>
                <p className="text-xs max-w-xs">
                  Enter a prompt on the left and click <strong>Generate Image</strong> to create one for free.
                </p>
              </div>
            )}
          </div>

          {/* History gallery */}
          <div className="shrink-0 space-y-3 pb-4">
            <div className="flex items-center justify-between">
              <h2 className="text-xs font-semibold uppercase tracking-wide text-slate-600 dark:text-slate-300">
                Recent Generated Images ({gallery.length})
              </h2>
              <button
                type="button"
                onClick={loadGallery}
                disabled={loadingGallery}
                className="inline-flex items-center gap-1 text-[11px] font-medium text-slate-500 hover:text-violet-600 disabled:opacity-50"
              >
                <RefreshCw className={`h-3 w-3 ${loadingGallery ? 'animate-spin' : ''}`} />
                Refresh
              </button>
            </div>

            {loadingGallery && gallery.length === 0 ? (
              <div className="flex items-center gap-2 text-xs text-slate-400 py-4">
                <Loader2 className="h-4 w-4 animate-spin" /> Loading gallery…
              </div>
            ) : gallery.length === 0 ? (
              <div className="rounded-xl border border-dashed border-slate-200 dark:border-slate-800 p-6 text-center text-xs text-slate-400">
                Your generated images will appear here automatically.
              </div>
            ) : (
              <div className="grid grid-cols-2 sm:grid-cols-3 xl:grid-cols-4 gap-3">
                {gallery.map((item) => {
                  const isAct = activeImage?.file_id === item.id;
                  return (
                    <div
                      key={item.id}
                      onClick={() => selectGalleryItem(item)}
                      className={`group relative overflow-hidden rounded-xl border cursor-pointer bg-white dark:bg-slate-900 transition-all ${
                        isAct
                          ? 'border-violet-500 ring-2 ring-violet-500/20'
                          : 'border-slate-200 dark:border-slate-800 hover:border-violet-300 dark:hover:border-violet-700'
                      }`}
                    >
                      <div className="aspect-square w-full overflow-hidden bg-slate-100 dark:bg-slate-950">
                        <img
                          src={buildFileUrl(item.download_url)}
                          alt={item.extracted_preview || item.original_name}
                          loading="lazy"
                          className="h-full w-full object-cover transition-transform group-hover:scale-105"
                        />
                      </div>
                      <button
                        type="button"
                        onClick={(e) => handleDelete(item.id, e)}
                        disabled={deletingId === item.id}
                        title="Delete image"
                        aria-label={`Delete ${item.original_name}`}
                        className="absolute top-1.5 right-1.5 rounded-lg bg-slate-900/75 hover:bg-rose-600 p-1.5 text-white opacity-0 group-hover:opacity-100 transition-opacity disabled:opacity-50"
                      >
                        {deletingId === item.id ? (
                          <Loader2 className="h-3 w-3 animate-spin" />
                        ) : (
                          <Trash2 className="h-3 w-3" />
                        )}
                      </button>
                      <div className="truncate px-2 py-1.5 text-[10px] text-slate-600 dark:text-slate-300">
                        {item.extracted_preview || item.original_name}
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        </section>
      </div>

      {/* Lightbox */}
      {lightboxOpen && activeUrl && (
        <div
          onClick={() => setLightboxOpen(false)}
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/90 p-6 backdrop-blur-sm"
        >
          <button
            type="button"
            onClick={() => setLightboxOpen(false)}
            aria-label="Close fullscreen preview"
            className="absolute top-4 right-4 rounded-xl bg-slate-800 hover:bg-slate-700 p-2 text-white"
          >
            <X className="h-5 w-5" />
          </button>
          <img
            src={activeUrl}
            alt={activeImage?.prompt || activeImage?.filename}
            onClick={(e) => e.stopPropagation()}
            className="max-h-full max-w-full rounded-xl object-contain shadow-2xl"
          />
        </div>
      )}
    </div>
  );
}
