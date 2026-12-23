import { useCallback, useEffect, useState } from 'react';
import { FolderKanban, MessageSquare, Plus, Trash2 } from 'lucide-react';
import { api } from '../services/api';

export default function ProjectsPage({ onOpenProjectChat }) {
  const [projects, setProjects] = useState([]);
  const [loading, setLoading] = useState(true);
  const [showCreate, setShowCreate] = useState(false);
  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  const [error, setError] = useState('');

  const loadProjects = useCallback(async () => {
    setLoading(true);
    try {
      const data = await api.listProjects();
      setProjects(data);
    } catch (err) {
      setError(err.message);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadProjects();
  }, [loadProjects]);

  const handleCreate = async (e) => {
    e.preventDefault();
    if (!name.trim()) return;
    setError('');
    try {
      const created = await api.createProject({
        name: name.trim(),
        description: description.trim(),
      });
      setProjects((prev) => [created, ...prev]);
      setName('');
      setDescription('');
      setShowCreate(false);
    } catch (err) {
      setError(err.message);
    }
  };

  const handleDelete = async (id) => {
    try {
      await api.deleteProject(id);
      setProjects((prev) => prev.filter((p) => p.id !== id));
    } catch (err) {
      setError(err.message);
    }
  };

  return (
    <div className="h-full overflow-y-auto px-4 py-8 sm:px-8">
      <div className="mx-auto max-w-5xl space-y-6">
        <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-4">
          <div>
            <h1 className="text-2xl font-bold tracking-tight text-slate-900 dark:text-white">
              Projects
            </h1>
            <p className="mt-1 text-sm text-slate-500 dark:text-slate-400">
              Keep your conversations, documents, and tasks neatly organized.
            </p>
          </div>
          <button
            type="button"
            onClick={() => setShowCreate((prev) => !prev)}
            className="inline-flex items-center justify-center gap-2 rounded-xl ascen-gradient px-4 py-2.5 text-sm font-semibold text-white shadow-soft hover:opacity-95 transition-opacity"
          >
            <Plus className="h-4 w-4" />
            New Project
          </button>
        </div>

        {error && (
          <div className="rounded-xl border border-rose-200 bg-rose-50 dark:bg-rose-950/30 dark:border-rose-800/60 px-4 py-3 text-xs text-rose-700 dark:text-rose-300">
            {error}
          </div>
        )}

        {showCreate && (
          <form
            onSubmit={handleCreate}
            className="rounded-2xl border border-blue-200/80 dark:border-violet-500/30 bg-white dark:bg-slate-900 p-5 shadow-card space-y-4"
          >
            <div className="grid grid-cols-1 gap-4">
              <div>
                <label className="block text-xs font-medium text-slate-700 dark:text-slate-300 mb-1">
                  Project name
                </label>
                <input
                  type="text"
                  required
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  placeholder="e.g., Product Launch Plan"
                  className="w-full rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 px-3.5 py-2.5 text-sm focus:border-blue-400 focus:outline-none"
                />
              </div>
              <div>
                <label className="block text-xs font-medium text-slate-700 dark:text-slate-300 mb-1">
                  Description (optional)
                </label>
                <textarea
                  rows={2}
                  value={description}
                  onChange={(e) => setDescription(e.target.value)}
                  placeholder="Brief goal or context for this project..."
                  className="w-full rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 px-3.5 py-2.5 text-sm focus:border-blue-400 focus:outline-none"
                />
              </div>
            </div>
            <div className="flex items-center justify-end gap-2">
              <button
                type="button"
                onClick={() => setShowCreate(false)}
                className="rounded-xl border border-slate-200 dark:border-slate-700 px-4 py-2 text-xs font-medium text-slate-600 dark:text-slate-300"
              >
                Cancel
              </button>
              <button
                type="submit"
                className="rounded-xl ascen-gradient px-4 py-2 text-xs font-semibold text-white"
              >
                Create Project
              </button>
            </div>
          </form>
        )}

        {loading ? (
          <div className="py-12 text-center text-sm text-slate-400">Loading projects...</div>
        ) : projects.length === 0 ? (
          <div className="rounded-3xl border border-dashed border-slate-300 dark:border-slate-700 p-12 text-center space-y-3">
            <div className="mx-auto flex h-12 w-12 items-center justify-center rounded-2xl ascen-gradient-soft text-violet-600 dark:text-violet-300">
              <FolderKanban className="h-6 w-6" />
            </div>
            <div className="text-sm font-semibold text-slate-800 dark:text-slate-100">
              No projects yet
            </div>
            <p className="text-xs text-slate-500 dark:text-slate-400 max-w-sm mx-auto">
              Create your first project to group related chats, uploaded files, and tasks together.
            </p>
          </div>
        ) : (
          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4">
            {projects.map((project) => (
              <div
                key={project.id}
                className="flex flex-col justify-between rounded-2xl border border-slate-200/80 dark:border-slate-800 bg-white dark:bg-slate-900 p-5 shadow-card hover:border-blue-300 dark:hover:border-violet-500/40 transition-all"
              >
                <div className="space-y-2">
                  <div className="flex items-start justify-between gap-2">
                    <div className="flex h-9 w-9 items-center justify-center rounded-xl bg-sky-50 dark:bg-slate-800 text-blue-600 dark:text-sky-400">
                      <FolderKanban className="h-4 w-4" />
                    </div>
                    <span className="rounded-full bg-violet-50 dark:bg-violet-950/40 px-2.5 py-0.5 text-[11px] font-medium text-violet-700 dark:text-violet-300 capitalize">
                      {project.status}
                    </span>
                  </div>
                  <h3 className="text-base font-semibold text-slate-900 dark:text-white truncate">
                    {project.name}
                  </h3>
                  <p className="text-xs text-slate-500 dark:text-slate-400 line-clamp-2 min-h-[32px]">
                    {project.description || 'No description added.'}
                  </p>
                </div>

                <div className="mt-5 flex items-center justify-between pt-3 border-t border-slate-100 dark:border-slate-800">
                  <button
                    type="button"
                    onClick={() => onOpenProjectChat(project.id)}
                    className="inline-flex items-center gap-1.5 text-xs font-semibold text-blue-600 dark:text-violet-300 hover:underline"
                  >
                    <MessageSquare className="h-3.5 w-3.5" />
                    Open Chat
                  </button>
                  <button
                    type="button"
                    onClick={() => handleDelete(project.id)}
                    className="rounded-lg p-1.5 text-slate-400 hover:text-rose-500 hover:bg-rose-50 dark:hover:bg-rose-950/30 transition-colors"
                    aria-label={`Delete ${project.name}`}
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                  </button>
                </div>
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}
