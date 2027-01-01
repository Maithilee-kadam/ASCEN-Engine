import { useEffect, useRef, useState } from 'react';
import { getStoredToken, refreshAccessToken } from '../services/api';
import { logWsEvent } from '../utils/networkLogger';

export function useTaskWebSocket(onEvent, enabled = true) {
  const [connected, setConnected] = useState(false);
  const handlerRef = useRef(onEvent);
  handlerRef.current = onEvent;

  useEffect(() => {
    if (!enabled) return;

    const envWs = import.meta.env.VITE_WS_URL;
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const base = envWs || `${protocol}//${window.location.host}`;

    const MAX_HANDSHAKE_RETRIES = 5;
    const BASE_RECONNECT_MS = 4000;
    const MAX_RECONNECT_MS = 30000;

    let ws;
    let reconnectTimer;
    let pingTimer;
    let unmounted = false;
    let refreshingForWs = false;
    let authRefreshAttempted = false;
    let failedAttempts = 0;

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

    const scheduleReconnect = (delayMs) => {
      if (unmounted || reconnectTimer) return;
      reconnectTimer = window.setTimeout(connect, delayMs);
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
      logWsEvent({ event: 'connecting', detail: `${base}/ws/tasks` });
      try {
        ws = new WebSocket(url);
      } catch (err) {
        logWsEvent({ event: 'connect_error', detail: err?.message || 'failed' });
        return;
      }

      const currentWs = ws;
      let opened = false;

      currentWs.onopen = () => {
        if (unmounted || ws !== currentWs) return;
        opened = true;
        failedAttempts = 0;
        authRefreshAttempted = false;
        setConnected(true);
        logWsEvent({ event: 'connected', detail: `${base}/ws/tasks` });
        pingTimer = window.setInterval(() => {
          if (currentWs.readyState === WebSocket.OPEN) {
            currentWs.send('ping');
          }
        }, 25000);
      };

      currentWs.onmessage = (evt) => {
        try {
          const parsed = JSON.parse(evt.data);
          logWsEvent({ event: parsed.event || 'message', data: parsed.data });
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
        ws = null;
        setConnected(false);
        const code = evt?.code ?? 'unknown';
        logWsEvent({
          event: 'closed',
          detail: `code=${code}${opened ? '' : ' (handshake_failed)'}`,
        });

        // Normal auth rejection (4401) OR handshake rejected before open (browsers report
        // HTTP 403 from rejected JWT as close code 1006, never 4401).
        const shouldTryRefresh =
          evt?.code === 4401 || (!opened && !authRefreshAttempted);

        if (shouldTryRefresh) {
          if (refreshingForWs) return;
          refreshingForWs = true;
          authRefreshAttempted = true;
          try {
            const newToken = await refreshAccessToken();
            if (unmounted) return;
            if (!getStoredToken()) {
              // Session expired / tokens cleared — stop reconnecting completely.
              return;
            }
            if (newToken) {
              // refreshAccessToken() already dispatches 'ascen:token-refreshed',
              // which triggers handleTokenRefreshed() -> connect(). Avoid duplicate sockets.
              if (!ws) {
                failedAttempts = 0;
                authRefreshAttempted = false;
                connect();
              }
              return;
            }
          } finally {
            refreshingForWs = false;
          }
        }

        if (!getStoredToken()) {
          return;
        }

        if (!opened) {
          failedAttempts += 1;
          if (failedAttempts >= MAX_HANDSHAKE_RETRIES) {
            logWsEvent({
              event: 'reconnect_stopped',
              detail: `max_retries=${MAX_HANDSHAKE_RETRIES}`,
            });
            return;
          }
          const backoff = Math.min(
            BASE_RECONNECT_MS * 2 ** (failedAttempts - 1),
            MAX_RECONNECT_MS
          );
          scheduleReconnect(backoff);
          return;
        }

        scheduleReconnect(BASE_RECONNECT_MS);
      };

      currentWs.onerror = () => {
        if (currentWs.readyState === WebSocket.OPEN || currentWs.readyState === WebSocket.CONNECTING) {
          currentWs.close();
        }
      };
    };

    const handleTokenRefreshed = () => {
      if (unmounted) return;
      failedAttempts = 0;
      authRefreshAttempted = false;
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
