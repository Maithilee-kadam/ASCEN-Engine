import { useEffect, useRef, useState } from 'react';
import { getStoredToken, refreshAccessToken } from '../services/api';

export function useTaskWebSocket(onEvent, enabled = true) {
  const [connected, setConnected] = useState(false);
  const handlerRef = useRef(onEvent);
  handlerRef.current = onEvent;

  useEffect(() => {
    if (!enabled) return;

    const envWs = import.meta.env.VITE_WS_URL;
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const base = envWs || `${protocol}//${window.location.host}`;

    let ws;
    let reconnectTimer;
    let pingTimer;
    let unmounted = false;
    let refreshingForWs = false;

    const clearTimers = () => {
      if (pingTimer) {
        window.clearInterval(pingTimer);
        pingTimer = null;
      }
      if (reconnectTimer) {
        window.clearTimeout(reconnectTimer);
        reconnectTimer = null;
      }
    };

    const connect = () => {
      if (unmounted) return;
      clearTimers();
      // Always read the LATEST valid access token on every connect/reconnect!
      const token = getStoredToken();
      if (!token) {
        setConnected(false);
        return;
      }
      const url = `${base}/ws/tasks?token=${encodeURIComponent(token)}`;
      try {
        ws = new WebSocket(url);
      } catch {
        return;
      }

      const currentWs = ws;

      currentWs.onopen = () => {
        if (unmounted || ws !== currentWs) return;
        setConnected(true);
        pingTimer = window.setInterval(() => {
          if (currentWs.readyState === WebSocket.OPEN) {
            currentWs.send('ping');
          }
        }, 25000);
      };

      currentWs.onmessage = (evt) => {
        try {
          const parsed = JSON.parse(evt.data);
          if (handlerRef.current) {
            handlerRef.current(parsed.event, parsed.data);
          }
        } catch {
          // Ignore malformed payloads
        }
      };

      currentWs.onclose = async (evt) => {
        if (pingTimer) {
          window.clearInterval(pingTimer);
          pingTimer = null;
        }
        if (unmounted || ws !== currentWs) return;
        setConnected(false);

        // Unauthorized / expired JWT (4401): refresh ONCE instead of looping with stale token
        if (evt?.code === 4401) {
          if (refreshingForWs) return;
          refreshingForWs = true;
          try {
            const newToken = await refreshAccessToken();
            if (!unmounted && newToken) {
              connect();
            }
          } finally {
            refreshingForWs = false;
          }
          return;
        }

        reconnectTimer = window.setTimeout(connect, 4000);
      };

      currentWs.onerror = () => {
        if (currentWs.readyState === WebSocket.OPEN || currentWs.readyState === WebSocket.CONNECTING) {
          currentWs.close();
        }
      };
    };

    const handleTokenRefreshed = () => {
      if (unmounted) return;
      if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) {
        const oldWs = ws;
        ws = null;
        oldWs.close();
      }
      connect();
    };

    const handleSessionExpired = () => {
      clearTimers();
      setConnected(false);
      if (ws) {
        const oldWs = ws;
        ws = null;
        oldWs.close();
      }
    };

    window.addEventListener('ascen:token-refreshed', handleTokenRefreshed);
    window.addEventListener('ascen:session-expired', handleSessionExpired);

    connect();

    return () => {
      unmounted = true;
      window.removeEventListener('ascen:token-refreshed', handleTokenRefreshed);
      window.removeEventListener('ascen:session-expired', handleSessionExpired);
      clearTimers();
      if (ws) {
        const oldWs = ws;
        ws = null;
        oldWs.close();
      }
    };
  }, [enabled]);

  return { connected };
}
