import { useCallback, useRef, useState } from 'react';
import {
  FileSearch,
  FolderPlus,
  Image as ImageIcon,
  MessageSquarePlus,
  Sparkles,
} from 'lucide-react';
import FolderAttachmentChip, { EMPTY_WS_UPLOAD } from '../components/FolderAttachmentChip';
import PromptComposer from '../components/PromptComposer';
import { useAuth } from '../context/AuthContext';
import { api } from '../services/api';

export default function HomePage({ onQuickSubmit, onQuickAction }) {
  const { user } = useAuth();
  const [prompt, setPrompt] = useState('');
  const [attachments, setAttachments] = useState([]);
  const [mode, setMode] = useState('auto');
  const [attachedWorkspace, setAttachedWorkspace] = useState(null);
  const [workspaceUpload, setWorkspaceUpload] = useState(EMPTY_WS_UPLOAD);
  const attachedWorkspaceRef = useRef(null);
  const uploadPromiseRef = useRef(null);

  const firstName = (user?.full_name || 'there').split(' ')[0];

  const handleUploadProjectFolder = useCallback(async (fileList) => {
    if (!fileList || fileList.length === 0) return;
    const firstRel = fileList[0].webkitRelativePath || '';
    const folderName = firstRel.includes('/') ? firstRel.split('/')[0] : 'Uploaded Folder';

    setWorkspaceUpload({
      status: 'uploading',
      name: folderName,
      fileCount: fileList.length,
      error: '',
    });

    const runUpload = (async () => {
      try {
        const detail = await api.uploadWorkspaceFolder(fileList, folderName);
        attachedWorkspaceRef.current = detail;
        setAttachedWorkspace(detail);
        setWorkspaceUpload({
          status: 'ready',
          name: detail.name,
          fileCount: detail.files?.length || 0,
          error: '',
        });
        return detail;
      } catch (err) {
        attachedWorkspaceRef.current = null;
        setAttachedWorkspace(null);
        setWorkspaceUpload({
          status: 'error',
          name: folderName,
          fileCount: fileList.length,
          error: err?.message || 'Project folder upload failed.',
        });
        return null;
      } finally {
        if (uploadPromiseRef.current === runUpload) {
          uploadPromiseRef.current = null;
        }
      }
    })();

    uploadPromiseRef.current = runUpload;
    await runUpload;
  }, []);

  const handleRemoveAttachedWorkspace = useCallback(() => {
    attachedWorkspaceRef.current = null;
    setAttachedWorkspace(null);
    setWorkspaceUpload(EMPTY_WS_UPLOAD);
  }, []);

  const handleSend = async () => {
    const trimmed = prompt.trim();
    if (!trimmed) return;
    if (uploadPromiseRef.current) {
      await uploadPromiseRef.current;
    }
    const wsToSend = attachedWorkspaceRef.current;
    onQuickSubmit(trimmed, attachments, mode, wsToSend);
    setPrompt('');
    setAttachments([]);
    setMode('auto');
    attachedWorkspaceRef.current = null;
    setAttachedWorkspace(null);
    setWorkspaceUpload(EMPTY_WS_UPLOAD);
  };

  const quickActions = [
    {
      id: 'chat',
      title: 'Start a Chat',
      description: 'Ask questions, brainstorm ideas, or draft content',
      icon: MessageSquarePlus,
      accent: 'text-blue-600 dark:text-sky-400 bg-sky-50 dark:bg-sky-950/40',
      action: () => onQuickAction('chat'),
    },
    {
      id: 'project',
      title: 'Create a Project',
      description: 'Organize related conversations, files, and tasks',
      icon: FolderPlus,
      accent: 'text-violet-600 dark:text-violet-300 bg-violet-50 dark:bg-violet-950/40',
      action: () => onQuickAction('project'),
    },
    {
      id: 'image',
      title: 'Generate Images',
      description: 'Turn your text descriptions into custom visuals',
      icon: ImageIcon,
      accent: 'text-purple-600 dark:text-purple-300 bg-purple-50 dark:bg-purple-950/40',
      action: () => {
        setMode('image');
        setPrompt('Generate an image of ');
      },
    },
    {
      id: 'files',
      title: 'Analyze Files',
      description: 'Upload documents or images to extract insights',
      icon: FileSearch,
      accent: 'text-sky-600 dark:text-cyan-300 bg-cyan-50 dark:bg-cyan-950/40',
      action: () => onQuickAction('analyze'),
    },
  ];

  return (
    <div className="flex h-full flex-col items-center justify-center overflow-y-auto px-4 py-10 sm:px-8">
      <div className="w-full max-w-3xl space-y-8">
        {/* Welcome Heading */}
        <div className="text-center space-y-3">
          <div className="inline-flex items-center gap-2 rounded-full border border-blue-200/80 dark:border-violet-500/30 ascen-gradient-soft px-3.5 py-1 text-xs font-medium text-blue-700 dark:text-violet-200">
            <Sparkles className="h-3.5 w-3.5 text-violet-600 dark:text-violet-300" />
            <span>ASCEN Engine</span>
          </div>
          <h1 className="text-3xl sm:text-4xl font-bold tracking-tight text-slate-900 dark:text-white">
            Welcome back, {firstName}
          </h1>
          <p className="text-sm sm:text-base text-slate-500 dark:text-slate-400">
            What would you like to create, explore, or get done today?
          </p>
        </div>

        {/* Simple AI Prompt Box */}
        <PromptComposer
          value={prompt}
          onChange={(val) => {
            setPrompt(val);
            if (!val.trim() && mode === 'image') setMode('auto');
          }}
          onSend={handleSend}
          attachments={attachments}
          onAddAttachments={(files) => setAttachments((prev) => [...prev, ...files])}
          onRemoveAttachment={(id) =>
            setAttachments((prev) => prev.filter((f) => f.id !== id))
          }
          onUploadProjectFolder={handleUploadProjectFolder}
          folderUploading={workspaceUpload.status === 'uploading'}
          headerSlot={
            <FolderAttachmentChip
              workspace={attachedWorkspace}
              uploadState={workspaceUpload}
              onRemove={handleRemoveAttachedWorkspace}
            />
          }
          placeholder={
            mode === 'image'
              ? 'Describe the image you would like to generate...'
              : 'Type your instruction, attach a file, or use voice input...'
          }
          large
        />

        {/* Four Quick Actions */}
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-3.5">
          {quickActions.map((item) => {
            const Icon = item.icon;
            return (
              <button
                key={item.id}
                type="button"
                onClick={item.action}
                className="group flex items-start gap-4 rounded-2xl border border-slate-200/80 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 text-left shadow-card hover:border-blue-300 dark:hover:border-violet-500/50 hover:shadow-soft transition-all"
              >
                <div
                  className={`flex h-10 w-10 shrink-0 items-center justify-center rounded-xl ${item.accent} transition-transform group-hover:scale-105`}
                >
                  <Icon className="h-5 w-5" />
                </div>
                <div className="min-w-0">
                  <div className="text-sm font-semibold text-slate-900 dark:text-white">
                    {item.title}
                  </div>
                  <p className="mt-0.5 text-xs leading-relaxed text-slate-500 dark:text-slate-400">
                    {item.description}
                  </p>
                </div>
              </button>
            );
          })}
        </div>
      </div>
    </div>
  );
}
