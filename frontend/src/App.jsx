import { lazy, Suspense, useCallback, useState } from 'react';
import { Loader2, Menu, Sparkles } from 'lucide-react';
import AuthModal from './components/AuthModal';
import Sidebar from './components/Sidebar';
import { AuthProvider, useAuth } from './context/AuthContext';
import { ThemeProvider } from './context/ThemeContext';
import { useTaskWebSocket } from './hooks/useWebSocket';
import ApiKeysPage from './pages/ApiKeysPage';
import ChatPage from './pages/ChatPage';
import DocumentsDataPage from './pages/DocumentsDataPage';
import HomePage from './pages/HomePage';
import ImageGenPage from './pages/ImageGenPage';
import McpServersPage from './pages/McpServersPage';
import SettingsPage from './pages/SettingsPage';
import TaskManagerPage from './pages/TaskManagerPage';

const CodeWorkspacePage = lazy(() => import('./pages/CodeWorkspacePage'));

function WorkspaceShell() {
  const { user, loading, logout } = useAuth();
  const [activePage, setActivePage] = useState('home');
  const [mobileOpen, setMobileOpen] = useState(false);
  const [pendingChatPayload, setPendingChatPayload] = useState(null);
  const [pendingImagePrompt, setPendingImagePrompt] = useState(null);
  const [pendingWorkspaceId, setPendingWorkspaceId] = useState(null);
  const [activeConversationId, setActiveConversationId] = useState(() => {
    try {
      return localStorage.getItem('ascen_active_conversation_id') || null;
    } catch {
      return null;
    }
  });
  const [liveTaskEvent, setLiveTaskEvent] = useState(null);

  const handleActiveConversationChange = useCallback((convId) => {
    const next = convId || null;
    setActiveConversationId(next);
    try {
      if (next) {
        localStorage.setItem('ascen_active_conversation_id', next);
      } else {
        localStorage.removeItem('ascen_active_conversation_id');
      }
    } catch {
      // ignore storage errors
    }
  }, []);

  const handleLogout = useCallback(() => {
    handleActiveConversationChange(null);
    return logout();
  }, [handleActiveConversationChange, logout]);

  const handleWsEvent = useCallback((event, data) => {
    setLiveTaskEvent({ event, data, ts: Date.now() });
  }, []);

  const handleOpenImageStudio = useCallback((promptText = '') => {
    setPendingImagePrompt(promptText ? { text: promptText, ts: Date.now() } : null);
    setActivePage('image-gen');
  }, []);

  const handleOpenWorkspace = useCallback((workspaceId) => {
    if (!workspaceId) return;
    setPendingWorkspaceId(workspaceId);
    setActivePage('code-workspace');
  }, []);

  useTaskWebSocket(handleWsEvent, Boolean(user));

  if (loading) {
    return (
      <div className="flex h-screen items-center justify-center bg-white dark:bg-slate-950">
        <Loader2 className="h-6 w-6 animate-spin text-violet-600" />
      </div>
    );
  }

  if (!user) {
    return <AuthModal />;
  }

  const handleQuickSubmit = (text, attachments, mode, workspace = null) => {
    setPendingChatPayload({ text, attachments, mode, workspace });
    setActivePage('chat');
  };

  const handleQuickAction = (action) => {
    if (action === 'image') {
      handleOpenImageStudio();
    } else if (action === 'analyze') {
      setActivePage('docs-data');
    } else if (action === 'chat') {
      setActivePage('chat');
    }
  };

  return (
    <div className="flex h-screen w-full overflow-hidden bg-white dark:bg-slate-950">
      <Sidebar
        activePage={activePage}
        onNavigate={setActivePage}
        user={user}
        onLogout={handleLogout}
        mobileOpen={mobileOpen}
        onCloseMobile={() => setMobileOpen(false)}
      />

      <div className="flex flex-1 flex-col h-full overflow-hidden">
        {/* Mobile header */}
        <header className="flex lg:hidden items-center justify-between border-b border-slate-200 dark:border-slate-800 px-4 py-3 bg-white dark:bg-slate-950">
          <button
            type="button"
            onClick={() => setMobileOpen(true)}
            className="rounded-lg p-1.5 text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800"
            aria-label="Open navigation"
          >
            <Menu className="h-5 w-5" />
          </button>
          <div className="flex items-center gap-2 font-semibold text-sm text-slate-900 dark:text-white">
            <Sparkles className="h-4 w-4 text-violet-600" />
            <span>ASCEN Engine</span>
          </div>
          <div className="w-8" />
        </header>

        <main className="flex-1 overflow-hidden">
          {activePage === 'home' && (
            <HomePage
              onQuickSubmit={handleQuickSubmit}
              onQuickAction={handleQuickAction}
            />
          )}
          {activePage === 'chat' && (
            <ChatPage
              initialPayload={pendingChatPayload}
              onConsumeInitialPayload={() => setPendingChatPayload(null)}
              initialConversationId={activeConversationId}
              liveTaskEvent={liveTaskEvent}
              onActiveConversationChange={handleActiveConversationChange}
              onOpenImageStudio={handleOpenImageStudio}
              onOpenWorkspace={handleOpenWorkspace}
            />
          )}
          {activePage === 'code-workspace' && (
            <Suspense
              fallback={
                <div className="flex h-full items-center justify-center bg-white dark:bg-slate-950 text-sm text-slate-500">
                  <Loader2 className="mr-2 h-5 w-5 animate-spin text-violet-600" />
                  Loading Code Workspace…
                </div>
              }
            >
              <CodeWorkspacePage
                liveTaskEvent={liveTaskEvent}
                initialWorkspaceId={pendingWorkspaceId}
                onConsumeInitialWorkspace={() => setPendingWorkspaceId(null)}
              />
            </Suspense>
          )}
          {activePage === 'image-gen' && (
            <ImageGenPage
              initialPromptPayload={pendingImagePrompt}
              onConsumeInitialPrompt={() => setPendingImagePrompt(null)}
            />
          )}
          {activePage === 'docs-data' && <DocumentsDataPage />}
          {activePage === 'tasks' && (
            <TaskManagerPage
              liveTaskEvent={liveTaskEvent}
              onOpenWorkspace={handleOpenWorkspace}
            />
          )}
          {activePage === 'api-keys' && (
            <ApiKeysPage
              activeConversationId={activeConversationId}
              liveTaskEvent={liveTaskEvent}
            />
          )}
          {activePage === 'mcp-servers' && <McpServersPage />}
          {activePage === 'settings' && <SettingsPage />}
        </main>
      </div>
    </div>
  );
}

export default function App() {
  return (
    <ThemeProvider>
      <AuthProvider>
        <WorkspaceShell />
      </AuthProvider>
    </ThemeProvider>
  );
}
