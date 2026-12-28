import {
  ChevronDown,
  ChevronRight,
  Copy,
  Database,
  FileCode2,
  FileJson,
  FileText,
  Folder,
  FolderOpen,
  Image as ImageIcon,
  Pencil,
  Settings,
  Trash2,
} from 'lucide-react';

export function classifyToolCategory(toolName) {
  const t = String(toolName || '').toLowerCase();
  if (t.includes('read') || t.includes('get_file') || t.includes('list')) return 'File Read';
  if (t.includes('search') || t.includes('find') || t.includes('grep')) return 'File Search';
  if (t.includes('analyz') || t.includes('summary') || t.includes('api_map')) return 'Project Analysis';
  if (
    t.includes('write') ||
    t.includes('edit') ||
    t.includes('stage') ||
    t.includes('create') ||
    t.includes('delete') ||
    t.includes('rename')
  ) {
    return 'File Modification';
  }
  if (t.includes('verif') || t.includes('test') || t.includes('lint') || t.includes('build')) {
    return 'Verification';
  }
  return 'Code Analysis';
}

export function formatBytes(bytes) {
  const n = Number(bytes);
  if (!Number.isFinite(n) || n <= 0) return '';
  if (n < 1024) return `${n}B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)}K`;
  return `${(n / (1024 * 1024)).toFixed(1)}M`;
}

export function FileTypeIcon({ name, className = 'h-3.5 w-3.5 shrink-0' }) {
  const low = String(name || '').toLowerCase();
  if (low.endsWith('.json')) return <FileJson className={`${className} text-amber-500`} />;
  if (low.endsWith('.md') || low.endsWith('.txt') || low.endsWith('.rst')) {
    return <FileText className={`${className} text-slate-400`} />;
  }
  if (low.endsWith('.sql') || low.endsWith('.db') || low.endsWith('.prisma')) {
    return <Database className={`${className} text-cyan-500`} />;
  }
  if (/\.(png|jpe?g|gif|svg|webp|ico)$/.test(low)) {
    return <ImageIcon className={`${className} text-pink-400`} />;
  }
  if (
    /\.(yml|yaml|toml|ini|properties|cfg|conf|env)$/.test(low) ||
    low === 'dockerfile' ||
    low.endsWith('config.js') ||
    low.endsWith('config.ts')
  ) {
    return <Settings className={`${className} text-slate-400`} />;
  }
  if (low.endsWith('.py')) return <FileCode2 className={`${className} text-sky-500`} />;
  if (/\.(js|jsx|mjs|cjs)$/.test(low)) return <FileCode2 className={`${className} text-yellow-500`} />;
  if (/\.(ts|tsx)$/.test(low)) return <FileCode2 className={`${className} text-blue-500`} />;
  if (low.endsWith('.java') || low.endsWith('.kt')) return <FileCode2 className={`${className} text-orange-500`} />;
  if (/\.(css|scss|html)$/.test(low)) return <FileCode2 className={`${className} text-violet-400`} />;
  return <FileCode2 className={`${className} text-slate-400`} />;
}

export function buildFileTree(files) {
  const root = { name: '', path: '', type: 'dir', children: {} };
  for (const f of files) {
    const parts = f.path.split('/');
    let cur = root;
    let running = '';
    for (let i = 0; i < parts.length; i += 1) {
      const part = parts[i];
      running = running ? `${running}/${part}` : part;
      const isFile = i === parts.length - 1;
      if (isFile) {
        cur.children[part] = {
          name: part,
          path: f.path,
          type: 'file',
          meta: f,
        };
      } else {
        if (!cur.children[part]) {
          cur.children[part] = { name: part, path: running, type: 'dir', children: {} };
        }
        cur = cur.children[part];
      }
    }
  }
  return root;
}

export function stageBadge(action) {
  if (action === 'create') {
    return { label: 'A', cls: 'bg-emerald-100 text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300' };
  }
  if (action === 'update') {
    return { label: 'M', cls: 'bg-amber-100 text-amber-700 dark:bg-amber-950/60 dark:text-amber-300' };
  }
  if (action === 'delete') {
    return { label: 'D', cls: 'bg-rose-100 text-rose-700 dark:bg-rose-950/60 dark:text-rose-300' };
  }
  return null;
}

export function TreeNode({
  node,
  depth,
  expanded,
  onToggleDir,
  activePath,
  onSelectFile,
  onRenameFile,
  onDuplicateFile,
  onDeleteFile,
}) {
  const entries = Object.values(node.children || {}).sort((a, b) => {
    if (a.type !== b.type) return a.type === 'dir' ? -1 : 1;
    return a.name.localeCompare(b.name);
  });

  return entries.map((item) => {
    if (item.type === 'dir') {
      const isOpen = expanded[item.path] !== false;
      return (
        <div key={item.path}>
          <button
            type="button"
            onClick={() => onToggleDir(item.path)}
            style={{ paddingLeft: `${depth * 12 + 8}px` }}
            className="w-full flex items-center gap-1.5 rounded-lg py-1 pr-2 text-left text-xs font-medium text-slate-700 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800/70"
          >
            {isOpen ? (
              <ChevronDown className="h-3.5 w-3.5 shrink-0 text-slate-400" />
            ) : (
              <ChevronRight className="h-3.5 w-3.5 shrink-0 text-slate-400" />
            )}
            {isOpen ? (
              <FolderOpen className="h-3.5 w-3.5 shrink-0 text-sky-500" />
            ) : (
              <Folder className="h-3.5 w-3.5 shrink-0 text-sky-500" />
            )}
            <span className="truncate">{item.name}</span>
          </button>
          {isOpen && (
            <TreeNode
              node={item}
              depth={depth + 1}
              expanded={expanded}
              onToggleDir={onToggleDir}
              activePath={activePath}
              onSelectFile={onSelectFile}
              onRenameFile={onRenameFile}
              onDuplicateFile={onDuplicateFile}
              onDeleteFile={onDeleteFile}
            />
          )}
        </div>
      );
    }

    const badge = stageBadge(item.meta?.staged_action);
    const active = activePath === item.path;
    const sizeLabel = formatBytes(item.meta?.size_bytes);
    const metaTitle = [
      item.path,
      item.meta?.language ? `lang: ${item.meta.language}` : null,
      item.meta?.role ? `role: ${item.meta.role}` : null,
      sizeLabel ? `size: ${sizeLabel}` : null,
    ]
      .filter(Boolean)
      .join(' · ');
    return (
      <div
        key={item.path}
        title={metaTitle}
        style={{ paddingLeft: `${depth * 12 + 24}px` }}
        className={`group w-full flex items-center justify-between gap-1 rounded-lg py-1 pr-1.5 text-left text-xs transition-colors ${
          active
            ? 'bg-sky-50 text-blue-700 dark:bg-violet-950/50 dark:text-violet-200 font-semibold'
            : 'text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800/70'
        }`}
      >
        <button
          type="button"
          onClick={() => onSelectFile(item.path)}
          className="flex flex-1 items-center gap-1.5 min-w-0 text-left"
        >
          <FileTypeIcon name={item.name} />
          <span className="truncate">{item.name}</span>
        </button>
        <span className="flex items-center gap-0.5 shrink-0">
          {sizeLabel && (
            <span className="group-hover:hidden text-[9px] font-mono text-slate-400">
              {sizeLabel}
            </span>
          )}
          {badge && (
            <span className={`rounded px-1 text-[10px] font-bold ${badge.cls}`}>
              {badge.label}
            </span>
          )}
          {onDuplicateFile && item.meta?.staged_action !== 'delete' && (
            <button
              type="button"
              onClick={(e) => {
                e.stopPropagation();
                onDuplicateFile(item.path);
              }}
              title={`Duplicate ${item.path}`}
              className="hidden group-hover:inline-flex rounded p-0.5 text-slate-400 hover:text-emerald-600 hover:bg-slate-200 dark:hover:bg-slate-700"
              aria-label={`Duplicate ${item.name}`}
            >
              <Copy className="h-2.5 w-2.5" />
            </button>
          )}
          {onRenameFile && item.meta?.staged_action !== 'create' && (
            <button
              type="button"
              onClick={(e) => {
                e.stopPropagation();
                onRenameFile(item.path);
              }}
              title={`Rename ${item.path}`}
              className="hidden group-hover:inline-flex rounded p-0.5 text-slate-400 hover:text-blue-600 hover:bg-slate-200 dark:hover:bg-slate-700"
              aria-label={`Rename ${item.name}`}
            >
              <Pencil className="h-2.5 w-2.5" />
            </button>
          )}
          {onDeleteFile && item.meta?.staged_action !== 'create' && (
            <button
              type="button"
              onClick={(e) => {
                e.stopPropagation();
                onDeleteFile(item.path);
              }}
              title={`Delete ${item.path}`}
              className="hidden group-hover:inline-flex rounded p-0.5 text-slate-400 hover:text-rose-600 hover:bg-rose-50 dark:hover:bg-rose-950/40"
              aria-label={`Delete ${item.name}`}
            >
              <Trash2 className="h-2.5 w-2.5" />
            </button>
          )}
        </span>
      </div>
    );
  });
}

export function CodeLinesView({ content }) {
  const lines = (content || '').split('\n');
  return (
    <div className="font-mono text-xs leading-5 overflow-auto h-full bg-slate-950 text-slate-100 p-3">
      {lines.map((line, i) => (
        <div key={i} className="flex hover:bg-slate-900/80">
          <span className="w-10 shrink-0 select-none pr-3 text-right text-slate-500">
            {i + 1}
          </span>
          <span className="whitespace-pre">{line || ' '}</span>
        </div>
      ))}
    </div>
  );
}

export function DiffLinesView({ diff }) {
  if (!diff) {
    return (
      <div className="flex h-full items-center justify-center text-xs text-slate-400">
        No line-level changes for this file.
      </div>
    );
  }
  const lines = diff.split('\n');
  return (
    <div className="font-mono text-xs leading-5 overflow-auto h-full bg-slate-950 text-slate-100 p-3">
      {lines.map((line, i) => {
        let cls = 'text-slate-300';
        if (line.startsWith('+') && !line.startsWith('+++')) {
          cls = 'bg-emerald-950/60 text-emerald-300';
        } else if (line.startsWith('-') && !line.startsWith('---')) {
          cls = 'bg-rose-950/60 text-rose-300';
        } else if (line.startsWith('@@')) {
          cls = 'bg-sky-950/60 text-sky-300 font-semibold';
        } else if (line.startsWith('---') || line.startsWith('+++')) {
          cls = 'text-slate-400 font-semibold';
        }
        return (
          <div key={i} className={`whitespace-pre px-2 ${cls}`}>
            {line || ' '}
          </div>
        );
      })}
    </div>
  );
}
