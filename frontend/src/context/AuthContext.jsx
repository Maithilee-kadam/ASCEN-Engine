import { createContext, useCallback, useContext, useEffect, useState } from 'react';
import {
  api,
  clearStoredTokens,
  getStoredRefreshToken,
  getStoredToken,
  onSessionExpired,
  refreshAccessToken,
  setAuthTokens,
} from '../services/api';

const AuthContext = createContext(null);

export function AuthProvider({ children }) {
  const [user, setUser] = useState(null);
  const [loading, setLoading] = useState(true);
  const [sessionMessage, setSessionMessage] = useState('');

  useEffect(() => {
    return onSessionExpired((msg) => {
      setUser(null);
      setSessionMessage(msg || 'Your session has expired. Please sign in again.');
    });
  }, []);

  const loadSession = useCallback(async () => {
    let token = getStoredToken();
    const refreshToken = getStoredRefreshToken();
    if (!token && !refreshToken) {
      setUser(null);
      setLoading(false);
      return;
    }
    if (!token && refreshToken) {
      token = await refreshAccessToken();
      if (!token) {
        setUser(null);
        setLoading(false);
        return;
      }
    }
    try {
      const me = await api.me();
      setUser(me);
      setSessionMessage('');
    } catch (err) {
      // Only clear session on auth failure (api.js already attempted refresh)
      if (err?.status === 401 || !getStoredRefreshToken()) {
        clearStoredTokens();
        setUser(null);
        setSessionMessage('Your session has expired. Please sign in again.');
      }
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadSession();
  }, [loadSession]);

  const login = async (email, password) => {
    const data = await api.login({ email, password });
    setAuthTokens(data.access_token, data.refresh_token);
    setSessionMessage('');
    setUser(data.user);
    return data.user;
  };

  const register = async (fullName, email, password) => {
    const data = await api.register({ full_name: fullName, email, password });
    setAuthTokens(data.access_token, data.refresh_token);
    setSessionMessage('');
    setUser(data.user);
    return data.user;
  };

  const logout = async () => {
    const refreshToken = getStoredRefreshToken();
    try {
      await api.logout(refreshToken);
    } catch {
      // Always complete local logout even if network call fails
    }
    clearStoredTokens();
    setSessionMessage('');
    setUser(null);
  };

  const refreshUser = async () => {
    const me = await api.me();
    setUser(me);
    return me;
  };

  return (
    <AuthContext.Provider
      value={{
        user,
        loading,
        sessionMessage,
        clearSessionMessage: () => setSessionMessage(''),
        login,
        register,
        logout,
        refreshUser,
      }}
    >
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth() {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error('useAuth must be used inside AuthProvider');
  return ctx;
}
