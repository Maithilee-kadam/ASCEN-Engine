import { useEffect, useState } from 'react';
import { CheckCircle2, Info, Moon, Sun } from 'lucide-react';
import { useAuth } from '../context/AuthContext';
import { useTheme } from '../context/ThemeContext';
import { api } from '../services/api';

export default function SettingsPage() {
  const { user, refreshUser, logout } = useAuth();
  const { theme, setTheme } = useTheme();
  const [fullName, setFullName] = useState(user?.full_name || '');
  const [currentPassword, setCurrentPassword] = useState('');
  const [newPassword, setNewPassword] = useState('');
  const [workspaceStatus, setWorkspaceStatus] = useState(null);
  const [notice, setNotice] = useState('');
  const [error, setError] = useState('');

  useEffect(() => {
    api.workspaceStatus().then(setWorkspaceStatus).catch(() => {});
  }, []);

  const handleSaveProfile = async (e) => {
    e.preventDefault();
    setNotice('');
    setError('');
    try {
      await api.updateProfile({ full_name: fullName.trim() });
      await refreshUser();
      setNotice('Profile updated.');
    } catch (err) {
      setError(err.message);
    }
  };

  const handleChangePassword = async (e) => {
    e.preventDefault();
    setNotice('');
    setError('');
    try {
      await api.changePassword({
        current_password: currentPassword,
        new_password: newPassword,
      });
      setCurrentPassword('');
      setNewPassword('');
      setNotice('Password changed successfully.');
    } catch (err) {
      setError(err.message);
    }
  };

  return (
    <div className="h-full overflow-y-auto px-4 py-8 sm:px-8">
      <div className="mx-auto max-w-2xl space-y-6">
        <div>
          <h1 className="text-2xl font-bold tracking-tight text-slate-900 dark:text-white">
            Settings
          </h1>
          <p className="mt-1 text-sm text-slate-500 dark:text-slate-400">
            Manage your account, appearance, and workspace preferences.
          </p>
        </div>

        {notice && (
          <div className="flex items-center gap-2 rounded-xl border border-emerald-200 bg-emerald-50 dark:bg-emerald-950/30 dark:border-emerald-800/60 px-4 py-3 text-xs text-emerald-700 dark:text-emerald-300">
            <CheckCircle2 className="h-4 w-4" />
            {notice}
          </div>
        )}

        {error && (
          <div className="rounded-xl border border-rose-200 bg-rose-50 dark:bg-rose-950/30 dark:border-rose-800/60 px-4 py-3 text-xs text-rose-700 dark:text-rose-300">
            {error}
          </div>
        )}

        {/* Workspace Status (intentionally non-technical) */}
        {workspaceStatus && (
          <div className="rounded-2xl border border-slate-200/80 dark:border-slate-800 bg-white dark:bg-slate-900 p-5 shadow-card flex items-start gap-3">
            <Info className="h-5 w-5 text-blue-500 shrink-0 mt-0.5" />
            <div className="space-y-1 text-xs">
              <div className="text-sm font-semibold text-slate-900 dark:text-white">
                Workspace Status:{' '}
                <span
                  className={
                    workspaceStatus.service_ready
                      ? 'text-emerald-600 dark:text-emerald-400'
                      : 'text-amber-600 dark:text-amber-400'
                  }
                >
                  {workspaceStatus.service_ready ? 'Ready' : 'Setup required'}
                </span>
              </div>
              <p className="text-slate-500 dark:text-slate-400">
                {workspaceStatus.service_ready
                  ? `Your workspace is connected and ready. Maximum file upload size is ${workspaceStatus.max_upload_size_mb} MB.`
                  : 'External AI credentials have not been configured on the server yet. Please update the backend environment configuration to enable live responses.'}
              </p>
            </div>
          </div>
        )}

        {/* Appearance */}
        <div className="rounded-2xl border border-slate-200/80 dark:border-slate-800 bg-white dark:bg-slate-900 p-5 shadow-card space-y-3">
          <h2 className="text-sm font-semibold text-slate-900 dark:text-white">Appearance</h2>
          <div className="grid grid-cols-2 gap-3">
            <button
              type="button"
              onClick={() => setTheme('light')}
              className={`flex items-center justify-center gap-2 rounded-xl border py-3 text-sm font-medium transition-all ${
                theme === 'light'
                  ? 'border-blue-400 bg-sky-50 text-blue-700'
                  : 'border-slate-200 dark:border-slate-700 text-slate-600 dark:text-slate-300'
              }`}
            >
              <Sun className="h-4 w-4" />
              Light
            </button>
            <button
              type="button"
              onClick={() => setTheme('dark')}
              className={`flex items-center justify-center gap-2 rounded-xl border py-3 text-sm font-medium transition-all ${
                theme === 'dark'
                  ? 'border-violet-500 bg-violet-950/40 text-violet-200'
                  : 'border-slate-200 dark:border-slate-700 text-slate-600 dark:text-slate-300'
              }`}
            >
              <Moon className="h-4 w-4" />
              Dark
            </button>
          </div>
        </div>

        {/* Profile */}
        <form
          onSubmit={handleSaveProfile}
          className="rounded-2xl border border-slate-200/80 dark:border-slate-800 bg-white dark:bg-slate-900 p-5 shadow-card space-y-4"
        >
          <h2 className="text-sm font-semibold text-slate-900 dark:text-white">Profile</h2>
          <div>
            <label className="block text-xs font-medium text-slate-600 dark:text-slate-300 mb-1">
              Full name
            </label>
            <input
              type="text"
              required
              minLength={2}
              value={fullName}
              onChange={(e) => setFullName(e.target.value)}
              className="w-full rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 px-3.5 py-2.5 text-sm focus:border-blue-400 focus:outline-none"
            />
          </div>
          <div>
            <label className="block text-xs font-medium text-slate-600 dark:text-slate-300 mb-1">
              Email
            </label>
            <input
              type="email"
              disabled
              value={user?.email || ''}
              className="w-full rounded-xl border border-slate-200 dark:border-slate-800 bg-slate-50 dark:bg-slate-950/50 px-3.5 py-2.5 text-sm text-slate-500"
            />
          </div>
          <button
            type="submit"
            className="rounded-xl ascen-gradient px-4 py-2 text-xs font-semibold text-white"
          >
            Save changes
          </button>
        </form>

        {/* Password */}
        <form
          onSubmit={handleChangePassword}
          className="rounded-2xl border border-slate-200/80 dark:border-slate-800 bg-white dark:bg-slate-900 p-5 shadow-card space-y-4"
        >
          <h2 className="text-sm font-semibold text-slate-900 dark:text-white">Security</h2>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <input
              type="password"
              required
              value={currentPassword}
              onChange={(e) => setCurrentPassword(e.target.value)}
              placeholder="Current password"
              className="w-full rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 px-3.5 py-2.5 text-sm focus:border-blue-400 focus:outline-none"
            />
            <input
              type="password"
              required
              minLength={8}
              value={newPassword}
              onChange={(e) => setNewPassword(e.target.value)}
              placeholder="New password (min 8 chars)"
              className="w-full rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 px-3.5 py-2.5 text-sm focus:border-blue-400 focus:outline-none"
            />
          </div>
          <div className="flex items-center justify-between pt-1">
            <button
              type="submit"
              className="rounded-xl ascen-gradient px-4 py-2 text-xs font-semibold text-white"
            >
              Update password
            </button>
            <button
              type="button"
              onClick={logout}
              className="rounded-xl border border-slate-200 dark:border-slate-700 px-4 py-2 text-xs font-medium text-slate-600 dark:text-slate-300 hover:bg-slate-50 dark:hover:bg-slate-800"
            >
              Sign out
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
