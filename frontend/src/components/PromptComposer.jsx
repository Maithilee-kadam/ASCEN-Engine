import { useEffect, useRef, useState } from 'react';
import {
  FileText,
  Film,
  FolderUp,
  Image as ImageIcon,
  Loader2,
  Mic,
  Paperclip,
  Plus,
  Send,
  Square,
  X,
} from 'lucide-react';
import { api } from '../services/api';
import { stopAllAudioPlayback } from './audioManager';

const MAX_RECORDING_SECONDS = 60;

function pickAudioMimeType() {
  if (typeof MediaRecorder === 'undefined') return { mimeType: '', ext: '.webm' };
  const candidates = [
    { mimeType: 'audio/webm;codecs=opus', ext: '.webm' },
    { mimeType: 'audio/webm', ext: '.webm' },
    { mimeType: 'audio/ogg;codecs=opus', ext: '.ogg' },
    { mimeType: 'audio/mp4', ext: '.mp4' },
  ];
  for (const c of candidates) {
    if (MediaRecorder.isTypeSupported?.(c.mimeType)) return c;
  }
  return { mimeType: '', ext: '.webm' };
}

function formatRecTime(secs) {
  const m = Math.floor(secs / 60);
  const s = secs % 60;
  return `${m}:${String(s).padStart(2, '0')}`;
}

export default function PromptComposer({
  value,
  onChange,
  onSend,
  onStop,
  attachments = [],
  onAddAttachments,
  onRemoveAttachment,
  onUploadProjectFolder,
  folderUploading = false,
  headerSlot = null,
  placeholder = 'Ask anything, describe a project, or attach a file...',
  isLoading = false,
  disabled = false,
  large = false,
}) {
  const fileInputRef = useRef(null);
  const folderInputRef = useRef(null);
  const plusMenuRef = useRef(null);
  const mediaRecorderRef = useRef(null);
  const mediaStreamRef = useRef(null);
  const chunksRef = useRef([]);
  const timerRef = useRef(null);
  const abortRef = useRef(null);
  const isRecordingRef = useRef(false);
  const cancelledRef = useRef(false);
  const valueRef = useRef(value);
  const onChangeRef = useRef(onChange);

  const [uploading, setUploading] = useState(false);
  const [plusMenuOpen, setPlusMenuOpen] = useState(false);
  const [recording, setRecording] = useState(false);
  const [transcribing, setTranscribing] = useState(false);
  const [recSeconds, setRecSeconds] = useState(0);
  const [speechLang, setSpeechLang] = useState('auto');
  const [composerError, setComposerError] = useState('');

  useEffect(() => {
    valueRef.current = value;
  }, [value]);

  useEffect(() => {
    onChangeRef.current = onChange;
  }, [onChange]);

  const cleanupStream = () => {
    if (timerRef.current) {
      clearInterval(timerRef.current);
      timerRef.current = null;
    }
    if (mediaStreamRef.current) {
      mediaStreamRef.current.getTracks().forEach((t) => t.stop());
      mediaStreamRef.current = null;
    }
  };

  useEffect(() => {
    return () => {
      cancelledRef.current = true;
      if (abortRef.current) abortRef.current.abort();
      if (mediaRecorderRef.current && mediaRecorderRef.current.state !== 'inactive') {
        try {
          mediaRecorderRef.current.stop();
        } catch {
          // ignore
        }
      }
      cleanupStream();
    };
  }, []);

  useEffect(() => {
    if (!plusMenuOpen) return;
    const handleOutside = (ev) => {
      if (plusMenuRef.current && !plusMenuRef.current.contains(ev.target)) {
        setPlusMenuOpen(false);
      }
    };
    const handleEsc = (ev) => {
      if (ev.key === 'Escape') setPlusMenuOpen(false);
    };
    document.addEventListener('mousedown', handleOutside);
    document.addEventListener('keydown', handleEsc);
    return () => {
      document.removeEventListener('mousedown', handleOutside);
      document.removeEventListener('keydown', handleEsc);
    };
  }, [plusMenuOpen]);

  const handleFolderChange = (e) => {
    const selected = Array.from(e.target.files || []);
    e.target.value = '';
    if (!selected.length) return;
    onUploadProjectFolder?.(selected);
  };

  const handleFileChange = async (e) => {
    const selected = Array.from(e.target.files || []);
    if (!selected.length) return;
    setComposerError('');
    setUploading(true);
    try {
      const uploaded = [];
      for (const file of selected) {
        const isVideo =
          (file.type || '').startsWith('video/') ||
          /\.(mp4|mov|mkv)$/i.test(file.name || '');
        if (isVideo) {
          const vRes = await api.uploadVideo(file);
          uploaded.push({
            id: vRes.file_id,
            original_name: vRes.data?.original_name || file.name,
            mime_type: vRes.data?.mime_type || file.type || 'video/mp4',
            download_url: vRes.url,
            video_tools: vRes.data?.video_tools,
          });
        } else {
          const res = await api.uploadFile(file);
          uploaded.push(res);
        }
      }
      onAddAttachments?.(uploaded);
    } catch (err) {
      setComposerError(err.message || 'Could not upload the selected file.');
    } finally {
      setUploading(false);
      if (fileInputRef.current) fileInputRef.current.value = '';
    }
  };

  const stopRecording = () => {
    isRecordingRef.current = false;
    setRecording(false);
    if (mediaRecorderRef.current && mediaRecorderRef.current.state !== 'inactive') {
      try {
        mediaRecorderRef.current.stop();
      } catch {
        cleanupStream();
      }
    } else {
      cleanupStream();
    }
  };

  const toggleVoice = async () => {
    setComposerError('');
    if (transcribing) return;

    if (isRecordingRef.current) {
      stopRecording();
      return;
    }

    if (!navigator.mediaDevices?.getUserMedia || typeof MediaRecorder === 'undefined') {
      setComposerError('Audio recording is not supported in this browser.');
      return;
    }

    // Stop any playing TTS audio so the microphone does not pick it up
    stopAllAudioPlayback();

    let stream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    } catch (err) {
      const name = err?.name || '';
      if (name === 'NotAllowedError' || name === 'PermissionDeniedError') {
        setComposerError(
          'Microphone permission was denied. Please allow microphone access in your browser settings.'
        );
      } else if (name === 'NotFoundError' || name === 'DevicesNotFoundError') {
        setComposerError('No microphone was found on this device.');
      } else if (name === 'NotReadableError') {
        setComposerError('Your microphone is busy in another application.');
      } else {
        setComposerError('Could not access the microphone. Please try again.');
      }
      return;
    }

    const { mimeType, ext } = pickAudioMimeType();
    let recorder;
    try {
      recorder = mimeType
        ? new MediaRecorder(stream, { mimeType })
        : new MediaRecorder(stream);
    } catch {
      stream.getTracks().forEach((t) => t.stop());
      setComposerError('Could not start audio recording with your browser.');
      return;
    }

    mediaStreamRef.current = stream;
    mediaRecorderRef.current = recorder;
    chunksRef.current = [];
    cancelledRef.current = false;
    isRecordingRef.current = true;
    setRecSeconds(0);
    setRecording(true);

    recorder.ondataavailable = (ev) => {
      if (ev.data && ev.data.size > 0) {
        chunksRef.current.push(ev.data);
      }
    };

    recorder.onerror = () => {
      isRecordingRef.current = false;
      setRecording(false);
      cleanupStream();
      setComposerError('Recording failed unexpectedly. Please try again.');
    };

    recorder.onstop = async () => {
      const chunks = chunksRef.current;
      chunksRef.current = [];
      isRecordingRef.current = false;
      setRecording(false);
      cleanupStream();

      if (cancelledRef.current) return;

      const resolvedType = (recorder.mimeType || mimeType || 'audio/webm').split(';', 1)[0];
      const blob = new Blob(chunks, { type: resolvedType });

      if (!blob || blob.size < 200) {
        setComposerError('The recording was empty or too short. Please speak clearly and try again.');
        return;
      }

      setTranscribing(true);
      const controller = new AbortController();
      abortRef.current = controller;
      try {
        const res = await api.transcribeAudio(blob, `recording${ext}`, speechLang, controller.signal);
        const transcript = (res?.result_text || '').trim();
        if (!transcript) {
          setComposerError('No clear speech was detected. Please try speaking again.');
          return;
        }
        const current = valueRef.current || '';
        onChangeRef.current((current ? `${current} ` : '') + transcript);
      } catch (err) {
        if (err?.name !== 'AbortError') {
          setComposerError(err.message || 'Could not transcribe audio. Please try again.');
        }
      } finally {
        abortRef.current = null;
        setTranscribing(false);
      }
    };

    recorder.start(250);
    timerRef.current = setInterval(() => {
      setRecSeconds((prev) => {
        const next = prev + 1;
        if (next >= MAX_RECORDING_SECONDS) {
          stopRecording();
        }
        return next;
      });
    }, 1000);
  };

  const handleKeyDown = (e) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      if (!isLoading && !folderUploading && !recording && !transcribing && value.trim()) {
        onSend();
      }
    }
  };

  return (
    <div className="w-full">
      <div
        className={`rounded-3xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 shadow-card focus-within:border-blue-400 dark:focus-within:border-violet-500 focus-within:ring-4 focus-within:ring-blue-100/70 dark:focus-within:ring-violet-500/15 transition-all ${
          large ? 'p-4' : 'p-3'
        }`}
      >
        {/* Attached project folder / header slot */}
        {headerSlot && <div className="mb-2.5">{headerSlot}</div>}

        {/* Attached files preview chips */}
        {attachments.length > 0 && (
          <div className="mb-2.5 flex flex-wrap gap-2 px-1">
            {attachments.map((file) => {
              const isImg = (file.mime_type || '').startsWith('image/');
              const isVid = (file.mime_type || '').startsWith('video/');
              return (
                <div
                  key={file.id}
                  className="inline-flex items-center gap-2 rounded-xl bg-sky-50 dark:bg-slate-800 border border-sky-200/80 dark:border-slate-700 px-3 py-1.5 text-xs text-slate-700 dark:text-slate-200"
                >
                  {isVid ? (
                    <Film className="h-3.5 w-3.5 text-sky-600 dark:text-sky-400" />
                  ) : isImg ? (
                    <ImageIcon className="h-3.5 w-3.5 text-violet-500" />
                  ) : (
                    <FileText className="h-3.5 w-3.5 text-blue-500" />
                  )}
                  <span className="max-w-[160px] truncate font-medium">
                    {file.original_name}
                  </span>
                  {isVid && file.video_tools?.available === false && (
                    <span
                      title={file.video_tools?.reason || 'ffmpeg not installed on host'}
                      className="rounded bg-amber-100 dark:bg-amber-950/60 px-1.5 py-0.5 text-[10px] font-medium text-amber-800 dark:text-amber-300"
                    >
                      no ffmpeg
                    </span>
                  )}
                  <button
                    type="button"
                    onClick={() => onRemoveAttachment?.(file.id)}
                    className="rounded-full p-0.5 text-slate-400 hover:text-slate-700 dark:hover:text-white"
                    aria-label={`Remove ${file.original_name}`}
                  >
                    <X className="h-3 w-3" />
                  </button>
                </div>
              );
            })}
          </div>
        )}

        <textarea
          value={value}
          onChange={(e) => onChange(e.target.value)}
          onKeyDown={handleKeyDown}
          placeholder={placeholder}
          rows={large ? 3 : 2}
          disabled={disabled || isLoading}
          className="w-full resize-none bg-transparent px-2 py-1 text-sm sm:text-base text-slate-900 dark:text-slate-100 placeholder:text-slate-400 dark:placeholder:text-slate-500 focus:outline-none disabled:opacity-60"
        />

        <div className="mt-2 flex items-center justify-between gap-2 pt-1 border-t border-slate-100 dark:border-slate-800">
          <div className="flex items-center gap-1.5">
            {onUploadProjectFolder && (
              <div ref={plusMenuRef} className="relative">
                <input
                  ref={folderInputRef}
                  type="file"
                  webkitdirectory="true"
                  directory=""
                  multiple
                  onChange={handleFolderChange}
                  className="hidden"
                  data-testid="project-folder-input"
                />
                <button
                  type="button"
                  onClick={() => setPlusMenuOpen((open) => !open)}
                  disabled={folderUploading || isLoading || recording}
                  aria-label="Add project folder"
                  aria-haspopup="menu"
                  aria-expanded={plusMenuOpen}
                  title="Add project folder"
                  className="inline-flex items-center justify-center rounded-xl p-1.5 text-slate-600 dark:text-slate-300 hover:bg-sky-50 dark:hover:bg-slate-800 hover:text-blue-700 dark:hover:text-sky-300 transition-colors disabled:opacity-50"
                >
                  {folderUploading ? (
                    <Loader2 className="h-4 w-4 animate-spin" />
                  ) : (
                    <Plus className="h-4 w-4" />
                  )}
                </button>

                {plusMenuOpen && (
                  <div
                    role="menu"
                    aria-label="Project options"
                    className="absolute bottom-full left-0 z-30 mb-2 min-w-[200px] rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 p-1 shadow-lg"
                  >
                    <button
                      type="button"
                      role="menuitem"
                      onClick={() => {
                        setPlusMenuOpen(false);
                        folderInputRef.current?.click();
                      }}
                      className="w-full flex items-center gap-2 rounded-lg px-3 py-2 text-left text-xs font-medium text-slate-700 dark:text-slate-200 hover:bg-sky-50 dark:hover:bg-slate-800 hover:text-blue-700 dark:hover:text-sky-300 whitespace-nowrap transition-colors"
                    >
                      <FolderUp className="h-4 w-4 shrink-0 text-violet-600 dark:text-violet-400" />
                      <span>Upload Project Folder</span>
                    </button>
                  </div>
                )}
              </div>
            )}

            <input
              ref={fileInputRef}
              type="file"
              multiple
              onChange={handleFileChange}
              className="hidden"
              accept=".pdf,.txt,.md,.csv,.json,.docx,.png,.jpg,.jpeg,.webp,.gif,.wav,.mp3,.webm,.m4a,.ogg,.mp4,.mov,.mkv"
            />
            <button
              type="button"
              onClick={() => fileInputRef.current?.click()}
              disabled={uploading || isLoading || recording}
              className="inline-flex items-center gap-1.5 rounded-xl px-3 py-1.5 text-xs font-medium text-slate-600 dark:text-slate-300 hover:bg-sky-50 dark:hover:bg-slate-800 hover:text-blue-700 dark:hover:text-sky-300 transition-colors disabled:opacity-50"
              title="Attach file"
            >
              <Paperclip className="h-4 w-4" />
              <span className="hidden sm:inline">{uploading ? 'Uploading...' : 'Attach'}</span>
            </button>

            <button
              type="button"
              onClick={toggleVoice}
              disabled={isLoading || transcribing}
              aria-label={recording ? 'Stop recording' : 'Voice input'}
              className={`inline-flex items-center gap-1.5 rounded-xl px-3 py-1.5 text-xs font-medium transition-colors disabled:opacity-50 ${
                recording
                  ? 'bg-rose-100 dark:bg-rose-900/40 text-rose-700 dark:text-rose-300'
                  : transcribing
                  ? 'bg-violet-100 dark:bg-violet-900/40 text-violet-700 dark:text-violet-300'
                  : 'text-slate-600 dark:text-slate-300 hover:bg-violet-50 dark:hover:bg-slate-800 hover:text-violet-700 dark:hover:text-violet-300'
              }`}
              title={recording ? 'Stop recording' : 'Voice input'}
            >
              {recording ? (
                <>
                  <Square className="h-3.5 w-3.5 fill-current" />
                  <span>Stop {formatRecTime(recSeconds)}</span>
                </>
              ) : transcribing ? (
                <>
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                  <span>Transcribing...</span>
                </>
              ) : (
                <>
                  <Mic className="h-4 w-4" />
                  <span className="hidden sm:inline">Voice</span>
                </>
              )}
            </button>

            <select
              value={speechLang}
              onChange={(e) => setSpeechLang(e.target.value)}
              disabled={recording || transcribing || isLoading}
              aria-label="Voice language"
              title="Voice recognition language"
              className="hidden sm:inline-block rounded-lg border border-slate-200 dark:border-slate-700 bg-transparent px-1.5 py-1 text-[11px] font-medium text-slate-500 dark:text-slate-400 focus:outline-none focus:border-violet-400 disabled:opacity-50"
            >
              <option value="auto">Auto</option>
              <option value="en">EN</option>
              <option value="hi">HI</option>
              <option value="mr">MR</option>
            </select>
          </div>

          {isLoading ? (
            <button
              type="button"
              onClick={onStop}
              className="inline-flex items-center gap-1.5 rounded-xl bg-rose-500 hover:bg-rose-600 px-4 py-2 text-xs font-semibold text-white transition-colors"
            >
              <Square className="h-3.5 w-3.5 fill-current" />
              Stop
            </button>
          ) : (
            <button
              type="button"
              onClick={onSend}
              disabled={!value.trim() || uploading || folderUploading || recording || transcribing || disabled}
              className="inline-flex items-center gap-1.5 rounded-xl ascen-gradient px-4 py-2 text-xs font-semibold text-white shadow-soft hover:opacity-95 transition-opacity disabled:opacity-40 disabled:cursor-not-allowed"
            >
              <Send className="h-3.5 w-3.5" />
              Send
            </button>
          )}
        </div>
      </div>

      {composerError && (
        <p role="alert" className="mt-2 px-2 text-xs text-rose-600 dark:text-rose-400">
          {composerError}
        </p>
      )}
    </div>
  );
}
