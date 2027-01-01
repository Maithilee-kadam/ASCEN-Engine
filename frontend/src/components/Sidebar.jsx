import {
  Code2,
  FileSpreadsheet,
  Home,
  Image as ImageIcon,
  KeyRound,
  ListChecks,
  LogOut,
  MessageSquare,
  Plug,
  Settings,
  Sparkles,
  X,
} from 'lucide-react';
import ThemeToggle from './ThemeToggle';

const NAV_ITEMS = [
  { id: 'home', label: 'Home', icon: Home },
  { id: 'chat', label: 'Chat', icon: MessageSquare },
  { id: 'code-workspace', label: 'Code Workspace', icon: Code2 },
  { id: 'image-gen', label: 'Image Studio', icon: ImageIcon },
  { id: 'docs-data', label: 'Docs & Data', icon: FileSpreadsheet },
  { id: 'tasks', label: 'Task Manager', icon: ListChecks },
  { id: 'api-keys', label: 'API Keys', icon: KeyRound },
  { id: 'mcp-servers', label: 'MCP Servers', icon: Plug },
  { id: 'settings', label: 'Settings', icon: Settings },
];

export default function Sidebar({
  activePage,
  onNavigate,
  user,
  onLogout,
  mobileOpen,
  onCloseMobile,
}) {
  const content = (
    <div className="flex h-full flex-col bg-white dark:bg-slate-950 border-r border-slate-200/80 dark:border-slate-800">
      {/* Branding */}
      <div className="flex items-center justify-between px-5 py-5">
        <button
          type="button"
          onClick={() => {
            onNavigate('home');
            onCloseMobile();
          }}
          className="flex items-center gap-3 text-left"
        >
          <div className="flex h-10 w-10 items-center justify-center rounded-2xl ascen-gradient text-white shadow-soft">
            <Sparkles className="h-5 w-5" />
          </div>
          <div>
            <div className="text-base font-bold tracking-tight text-slate-900 dark:text-white">
              ASCEN Engine
            </div>
            <div className="text-xs text-slate-500 dark:text-slate-400">
              AI Workspace
            </div>
          </div>
        </button>
        <button
          type="button"
          onClick={onCloseMobile}
          className="lg:hidden rounded-lg p-1.5 text-slate-500 hover:bg-slate-100 dark:hover:bg-slate-800"
          aria-label="Close navigation"
        >
          <X className="h-5 w-5" />
        </button>
      </div>

      {/* Navigation */}
      <nav className="flex-1 space-y-1 px-3 py-2" aria-label="Primary navigation">
        {NAV_ITEMS.map((item) => {
          const Icon = item.icon;
          const active = activePage === item.id;
          return (
            <button
              key={item.id}
              type="button"
              onClick={() => {
                onNavigate(item.id);
                onCloseMobile();
              }}
              className={`w-full flex items-center gap-3 rounded-xl px-3.5 py-2.5 text-sm font-medium transition-all ${
                active
                  ? 'ascen-gradient-soft text-blue-700 dark:text-violet-200 border border-blue-200/70 dark:border-violet-500/30 shadow-sm'
                  : 'text-slate-600 dark:text-slate-400 hover:bg-slate-100/80 dark:hover:bg-slate-900 hover:text-slate-900 dark:hover:text-slate-100'
              }`}
            >
              <Icon className={`h-4 w-4 ${active ? 'text-violet-600 dark:text-violet-300' : ''}`} />
              <span>{item.label}</span>
            </button>
          );
        })}
      </nav>

      {/* Bottom user controls */}
      <div className="border-t border-slate-200/80 dark:border-slate-800 p-4 space-y-3">
        <div className="flex items-center justify-between gap-2">
          <div className="min-w-0">
            <div className="truncate text-sm font-semibold text-slate-800 dark:text-slate-100">
              {user?.full_name || 'Guest'}
            </div>
            <div className="truncate text-xs text-slate-500 dark:text-slate-400">
              {user?.email || ''}
            </div>
          </div>
          <ThemeToggle />
        </div>
        <button
          type="button"
          onClick={onLogout}
          className="w-full flex items-center justify-center gap-2 rounded-xl border border-slate-200 dark:border-slate-700 py-2 text-xs font-medium text-slate-600 dark:text-slate-300 hover:bg-slate-50 dark:hover:bg-slate-900 transition-colors"
        >
          <LogOut className="h-3.5 w-3.5" />
          Sign out
        </button>
      </div>
    </div>
  );

  return (
    <>
      {/* Desktop sidebar */}
      <aside className="hidden lg:block w-64 shrink-0 h-full">{content}</aside>

      {/* Mobile drawer */}
      {mobileOpen && (
        <div className="fixed inset-0 z-50 lg:hidden flex">
          <div
            className="fixed inset-0 bg-slate-900/40 backdrop-blur-sm"
            onClick={onCloseMobile}
          />
          <aside className="relative z-10 w-72 max-w-[82vw] h-full shadow-2xl">
            {content}
          </aside>
        </div>
      )}
    </>
  );
}
