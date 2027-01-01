import { useCallback, useEffect, useRef, useState } from 'react';
import { Terminal } from '@xterm/xterm';
import { FitAddon } from '@xterm/addon-fit';
import { WebLinksAddon } from '@xterm/addon-web-links';
import '@xterm/xterm/css/xterm.css';
import {
  ChevronDown,
  Eraser,
  ExternalLink,
  Globe,
  Loader2,
  Maximize2,
  Minimize2,
  Plus,
  RotateCcw,
  Terminal as TerminalIcon,
  Trash2,
  X,
} from 'lucide-react';
import { api, getStoredToken, refreshAccessToken } from '../services/api';

const DEFAULT_RUNTIMES = [
  { id: 'dev', label: 'Dev Shell (Python + Node + Java + Maven + Git)' },
  { id: 'python', label: 'Python 3.12 (bash)' },
  { id: 'node', label: 'Node.js 20 (sh)' },
  { id: 'golang', label: 'Go 1.22 (sh)' },
  { id: 'rust', label: 'Rust 1.80 (sh)' },
  { id: 'gcc', label: 'C/C++ GCC 14 (bash)' },
  { id: 'java', label: 'Java 17 (bash)' },
  { id: 'ruby', label: 'Ruby 3.3 (bash)' },
];

const LOCAL_URL_RE = /https?:\/\/(?:localhost|127\.0\.0\.1|0\.0\.0\.0|172\.(?:1[6-9]|2\d|3[0-1])\.\d+\.\d+):(\d{2,5})(\/[^\s"'<>)\x1b]*)?/gi;
const STARTED_PORT_RE = /(?:Tomcat started on port|listening on port|running on port)\s+(\d{2,5})/gi;

function rewriteLocalhostUrl(uri, portMap) {
  try {
    const parsed = new URL(uri);
    const host = parsed.hostname.toLowerCase();
    const isLocalOrDocker =
      host === 'localhost' ||
      host === '127.0.0.1' ||
      host === '0.0.0.0' ||
      /^172\.(?:1[6-9]|2\d|3[0-1])\.\d+\.\d+$/.test(host);
    if (isLocalOrDocker) {
      const containerPort = parsed.port || (parsed.protocol === 'https:' ? '443' : '80');
      const hostPort = portMap?.[containerPort];
      if (hostPort) {
        parsed.hostname = '127.0.0.1';
        parsed.port = String(hostPort);
        return parsed.toString();
      }
    }
  } catch {
    // Return original URI if unparseable
  }
  return uri;
}

function makeSessionId() {
  const rand = Math.random().toString(36).slice(2, 10);
  return `term-${rand}`;
}

function buildTerminalWsUrl({ workspaceId, sessionId, runtime, cols, rows, network, token }) {
  const envWs = import.meta.env.VITE_WS_URL;
  const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  const base = envWs || `${protocol}//${window.location.host}`;
  const params = new URLSearchParams({
    token,
    session_id: sessionId,
    runtime: runtime || 'dev',
    cols: String(cols || 100),
    rows: String(rows || 24),
    network: network ? 'true' : 'false',
  });
  return `${base}/ws/workspaces/${encodeURIComponent(workspaceId)}/terminal?${params.toString()}`;
}

function TerminalPane({
  workspaceId,
  session,
  active,
  visible,
  onStatusChange,
  onPortsChange,
  onDetectedUrl,
  onExit,
  registerHandle,
}) {
  const containerRef = useRef(null);
  const termRef = useRef(null);
  const fitRef = useRef(null);
  const wsRef = useRef(null);
  const portMapRef = useRef(session.ports || {});
  const onStatusRef = useRef(onStatusChange);
  const onPortsRef = useRef(onPortsChange);
  const onDetectedUrlRef = useRef(onDetectedUrl);
  const onExitRef = useRef(onExit);
  onStatusRef.current = onStatusChange;
  onPortsRef.current = onPortsChange;
  onDetectedUrlRef.current = onDetectedUrl;
  onExitRef.current = onExit;
  portMapRef.current = session.ports || portMapRef.current;

  const [reconnectSeq, setReconnectSeq] = useState(0);

  useEffect(() => {
    registerHandle?.(session.sessionId, {
      clear: () => {
        termRef.current?.clear();
      },
      focus: () => {
        termRef.current?.focus();
      },
      fit: () => {
        try {
          fitRef.current?.fit();
          const t = termRef.current;
          const ws = wsRef.current;
          if (t && ws && ws.readyState === WebSocket.OPEN) {
            ws.send(JSON.stringify({ type: 'resize', cols: t.cols, rows: t.rows }));
          }
        } catch {
          // Ignore fit while container is zero-sized
        }
      },
      kill: () => {
        const ws = wsRef.current;
        if (ws && ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify({ type: 'kill' }));
        }
      },
      reconnect: () => {
        setReconnectSeq((n) => n + 1);
      },
    });
    return () => {
      registerHandle?.(session.sessionId, null);
    };
  }, [registerHandle, session.sessionId]);

  useEffect(() => {
    if (!containerRef.current || !workspaceId) return undefined;

    const term = new Terminal({
      cursorBlink: true,
      cursorStyle: 'block',
      fontSize: 13,
      fontFamily: "'Cascadia Code', 'JetBrains Mono', 'Fira Code', Menlo, Monaco, Consolas, monospace",
      lineHeight: 1.25,
      scrollback: 5000,
      convertEol: false,
      theme: {
        background: '#020617',
        foreground: '#e2e8f0',
        cursor: '#a78bfa',
        cursorAccent: '#020617',
        selectionBackground: 'rgba(139, 92, 246, 0.35)',
        black: '#0f172a',
        red: '#f87171',
        green: '#4ade80',
        yellow: '#facc15',
        blue: '#60a5fa',
        magenta: '#c084fc',
        cyan: '#22d3ee',
        white: '#cbd5e1',
        brightBlack: '#475569',
        brightRed: '#fca5a5',
        brightGreen: '#86efac',
        brightYellow: '#fde047',
        brightBlue: '#93c5fd',
        brightMagenta: '#d8b4fe',
        brightCyan: '#67e8f9',
        brightWhite: '#f8fafc',
      },
    });

    const fitAddon = new FitAddon();
    const linksAddon = new WebLinksAddon((_event, uri) => {
      const target = rewriteLocalhostUrl(uri, portMapRef.current);
      window.open(target, '_blank', 'noopener,noreferrer');
    });
    term.loadAddon(fitAddon);
    term.loadAddon(linksAddon);
    term.open(containerRef.current);

    termRef.current = term;
    fitRef.current = fitAddon;

    const sendResize = () => {
      try {
        if (!containerRef.current) return;
        const rect = containerRef.current.getBoundingClientRect();
        if (rect.width < 20 || rect.height < 20) return;
        fitAddon.fit();
        const ws = wsRef.current;
        if (ws && ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify({ type: 'resize', cols: term.cols, rows: term.rows }));
        }
      } catch {
        // Ignore transient layout states
      }
    };

    sendResize();

    let unmounted = false;
    let pingTimer = null;
    let authRetried = false;

    const connect = () => {
      if (unmounted) return;
      const token = getStoredToken();
      if (!token) {
        onStatusRef.current?.(session.sessionId, 'unavailable', 'Please sign in again.');
        term.writeln('\x1b[31m[Not authenticated — please sign in again.]\x1b[0m');
        return;
      }

      onStatusRef.current?.(session.sessionId, 'starting', 'Starting isolated Docker container...');
      const url = buildTerminalWsUrl({
        workspaceId,
        sessionId: session.sessionId,
        runtime: session.runtime,
        cols: term.cols || 100,
        rows: term.rows || 24,
        network: session.allowNetwork,
        token,
      });

      let ws;
      try {
        ws = new WebSocket(url);
      } catch (err) {
        onStatusRef.current?.(session.sessionId, 'unavailable', err?.message || 'WebSocket failed');
        return;
      }

      wsRef.current = ws;

      ws.onopen = () => {
        if (unmounted || wsRef.current !== ws) return;
        authRetried = false;
        pingTimer = window.setInterval(() => {
          if (ws.readyState === WebSocket.OPEN) {
            ws.send(JSON.stringify({ type: 'ping' }));
          }
        }, 25000);
      };

      ws.onmessage = (evt) => {
        if (unmounted || wsRef.current !== ws) return;
        try {
          const msg = JSON.parse(evt.data);
          if (msg.type === 'output' && typeof msg.data === 'string') {
            term.write(msg.data);
            // Strip ANSI escape codes when sniffing local dev server URLs
            const plain = msg.data.replace(/\x1b\[[0-9;?]*[a-zA-Z]/g, '');
            const needsHostFlag = /use --host to expose/i.test(plain);
            let match;
            LOCAL_URL_RE.lastIndex = 0;
            while ((match = LOCAL_URL_RE.exec(plain)) !== null) {
              const cPort = match[1];
              const mappedPort = portMapRef.current?.[cPort];
              if (mappedPort) {
                const pathPart = match[2] || '/';
                onDetectedUrlRef.current?.(session.sessionId, {
                  containerPort: cPort,
                  hostPort: mappedPort,
                  url: `http://127.0.0.1:${mappedPort}${pathPart}`,
                  needsHostFlag,
                });
              }
            }
            STARTED_PORT_RE.lastIndex = 0;
            while ((match = STARTED_PORT_RE.exec(plain)) !== null) {
              const cPort = match[1];
              const mappedPort = portMapRef.current?.[cPort];
              if (mappedPort) {
                onDetectedUrlRef.current?.(session.sessionId, {
                  containerPort: cPort,
                  hostPort: mappedPort,
                  url: `http://127.0.0.1:${mappedPort}/`,
                  needsHostFlag: false,
                });
              }
            }
          } else if (msg.type === 'status') {
            if (msg.ports && typeof msg.ports === 'object') {
              portMapRef.current = msg.ports;
              onPortsRef.current?.(session.sessionId, msg.ports);
            }
            onStatusRef.current?.(session.sessionId, msg.state, msg.message);
            if (msg.state === 'connected') {
              sendResize();
              if (active && visible) term.focus();
            } else if (msg.state === 'unavailable' && msg.message) {
              term.writeln(`\r\n\x1b[31m[${msg.message}]\x1b[0m`);
            }
          } else if (msg.type === 'exit') {
            onStatusRef.current?.(session.sessionId, 'exited', `Exited (code ${msg.code ?? 0})`);
            term.writeln(`\r\n\x1b[90m[Process exited with code ${msg.code ?? 0}]\x1b[0m`);
            onExitRef.current?.(session.sessionId, msg.code ?? 0);
          }
        } catch {
          // Ignore malformed payloads
        }
      };

      ws.onclose = async (evt) => {
        if (pingTimer) {
          window.clearInterval(pingTimer);
          pingTimer = null;
        }
        if (unmounted || wsRef.current !== ws) return;
        wsRef.current = null;
        if (evt.code === 4401 && !authRetried) {
          authRetried = true;
          const refreshed = await refreshAccessToken();
          if (refreshed && !unmounted) {
            connect();
            return;
          }
        }
        if (evt.code !== 1000) {
          onStatusRef.current?.(session.sessionId, (prev) =>
            prev === 'unavailable' || prev === 'exited' ? prev : 'disconnected'
          );
        }
      };

      ws.onerror = () => {
        if (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING) {
          ws.close();
        }
      };
    };

    const dataSub = term.onData((data) => {
      const ws = wsRef.current;
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: 'input', data }));
      }
    });

    const resizeObserver = new ResizeObserver(() => {
      sendResize();
    });
    resizeObserver.observe(containerRef.current);

    connect();

    return () => {
      unmounted = true;
      if (pingTimer) window.clearInterval(pingTimer);
      resizeObserver.disconnect();
      dataSub.dispose();
      const ws = wsRef.current;
      wsRef.current = null;
      if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) {
        ws.close(1000);
      }
      term.dispose();
      termRef.current = null;
      fitRef.current = null;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [workspaceId, session.sessionId, reconnectSeq]);

  // Re-fit and focus whenever this tab becomes active/visible
  useEffect(() => {
    if (!active || !visible) return undefined;
    const id = window.requestAnimationFrame(() => {
      try {
        fitRef.current?.fit();
        const t = termRef.current;
        const ws = wsRef.current;
        if (t && ws && ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify({ type: 'resize', cols: t.cols, rows: t.rows }));
        }
        t?.focus();
      } catch {
        // Ignore zero-size fit
      }
    });
    return () => window.cancelAnimationFrame(id);
  }, [active, visible]);

  return (
    <div
      ref={containerRef}
      className={`h-full w-full overflow-hidden bg-slate-950 px-1.5 py-1 ${
        active ? 'block' : 'hidden'
      }`}
    />
  );
}

export default function InteractiveTerminal({
  workspaceId,
  visible,
  maximized,
  onToggleMaximize,
  onClose,
}) {
  const [runtimes, setRuntimes] = useState(DEFAULT_RUNTIMES);
  const [dockerAvailable, setDockerAvailable] = useState(null);
  const [dockerReason, setDockerReason] = useState('');
  const [sessions, setSessions] = useState([]);
  const [activeSessionId, setActiveSessionId] = useState(null);
  const [selectedRuntime, setSelectedRuntime] = useState('dev');
  const [allowNetwork, setAllowNetwork] = useState(true);
  const [showRuntimeMenu, setShowRuntimeMenu] = useState(false);
  const [menuPos, setMenuPos] = useState({ top: null, bottom: null, left: 0 });
  const [hydratedWsId, setHydratedWsId] = useState(null);
  const handlesRef = useRef({});
  const counterRef = useRef(0);
  const menuRef = useRef(null);
  const menuBtnRef = useRef(null);

  const registerHandle = useCallback((sid, handle) => {
    if (handle) {
      handlesRef.current[sid] = handle;
    } else {
      delete handlesRef.current[sid];
    }
  }, []);

  const addSession = useCallback(
    (runtimeId = null, networkFlag = null) => {
      const rt = runtimeId || selectedRuntime || 'dev';
      const net = networkFlag !== null ? networkFlag : allowNetwork;
      counterRef.current += 1;
      const num = counterRef.current;
      const sid = makeSessionId();
      const shortName = rt === 'dev' || rt === 'python' ? 'bash' : rt;
      setSessions((prev) => [
        ...prev,
        {
          sessionId: sid,
          label: `${shortName} ${num}`,
          runtime: rt,
          allowNetwork: net,
          ports: {},
          detectedPorts: {},
          status: 'starting',
          statusMessage: 'Starting Docker container...',
        },
      ]);
      setActiveSessionId(sid);
      setShowRuntimeMenu(false);
    },
    [allowNetwork, selectedRuntime]
  );

  // Close runtime picker menu when clicking outside
  useEffect(() => {
    if (!showRuntimeMenu) return undefined;
    const onDocClick = (e) => {
      const inMenu = menuRef.current && menuRef.current.contains(e.target);
      const inBtn = menuBtnRef.current && menuBtnRef.current.contains(e.target);
      if (!inMenu && !inBtn) {
        setShowRuntimeMenu(false);
      }
    };
    const onClose = () => setShowRuntimeMenu(false);
    document.addEventListener('mousedown', onDocClick);
    window.addEventListener('resize', onClose);
    return () => {
      document.removeEventListener('mousedown', onDocClick);
      window.removeEventListener('resize', onClose);
    };
  }, [showRuntimeMenu]);

  const toggleRuntimeMenu = useCallback(() => {
    setShowRuntimeMenu((prev) => {
      const next = !prev;
      if (next && menuBtnRef.current) {
        const rect = menuBtnRef.current.getBoundingClientRect();
        const menuWidth = 224;
        const left = Math.max(8, Math.min(rect.left, window.innerWidth - menuWidth - 8));
        const spaceBelow = window.innerHeight - rect.bottom;
        if (spaceBelow < 240 && rect.top > 240) {
          setMenuPos({ top: null, bottom: window.innerHeight - rect.top + 6, left });
        } else {
          setMenuPos({ top: rect.bottom + 6, bottom: null, left });
        }
      }
      return next;
    });
  }, []);

  // Reset local tabs when switching workspace
  useEffect(() => {
    setSessions([]);
    setActiveSessionId(null);
    setHydratedWsId(null);
    counterRef.current = 0;
  }, [workspaceId]);

  // Load runtimes + restore any live backend PTY sessions when panel becomes visible
  useEffect(() => {
    if (!workspaceId || !visible || hydratedWsId === workspaceId) return undefined;
    let cancelled = false;
    (async () => {
      try {
        const [rtRes, sessRes] = await Promise.allSettled([
          api.getPtyTerminalRuntimes(workspaceId),
          api.listPtyTerminalSessions(workspaceId),
        ]);
        if (cancelled) return;

        if (rtRes.status === 'fulfilled' && rtRes.value) {
          const dockerInfo = rtRes.value.docker || {};
          setDockerAvailable(Boolean(dockerInfo.available));
          setDockerReason(dockerInfo.reason || '');
          const list = Array.isArray(rtRes.value.runtimes) ? rtRes.value.runtimes : [];
          if (list.length > 0) {
            const present = list.filter((r) => r.image_status === 'present');
            const displayList = present.length > 0 ? present : list;
            setRuntimes(displayList);
            if (!displayList.some((r) => r.id === selectedRuntime)) {
              setSelectedRuntime(displayList[0].id);
            }
          }
        }

        const live =
          sessRes.status === 'fulfilled' && Array.isArray(sessRes.value?.sessions)
            ? sessRes.value.sessions
            : [];
        if (live.length > 0) {
          const restored = live.map((s, idx) => ({
            sessionId: s.session_id,
            label: `${s.runtime === 'dev' || s.runtime === 'python' ? 'bash' : s.runtime} ${idx + 1}`,
            runtime: s.runtime || 'dev',
            allowNetwork: Boolean(s.allow_network),
            ports: s.ports || {},
            detectedPorts: {},
            status: 'starting',
            statusMessage: 'Reconnecting...',
          }));
          counterRef.current = restored.length;
          setSessions(restored);
          setActiveSessionId(restored[0].sessionId);
        } else {
          // Auto-create the first shell tab on open
          addSession();
        }
        setHydratedWsId(workspaceId);
      } catch {
        if (!cancelled) {
          addSession();
          setHydratedWsId(workspaceId);
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [workspaceId, visible, hydratedWsId, addSession, selectedRuntime]);

  const handleStatusChange = useCallback((sid, stateOrUpdater, message) => {
    setSessions((prev) =>
      prev.map((s) => {
        if (s.sessionId !== sid) return s;
        const nextState =
          typeof stateOrUpdater === 'function' ? stateOrUpdater(s.status) : stateOrUpdater;
        return {
          ...s,
          status: nextState,
          statusMessage: message !== undefined ? message : s.statusMessage,
        };
      })
    );
  }, []);

  const handlePortsChange = useCallback((sid, ports) => {
    setSessions((prev) =>
      prev.map((s) => (s.sessionId === sid ? { ...s, ports: ports || {} } : s))
    );
  }, []);

  const handleDetectedUrl = useCallback((sid, info) => {
    setSessions((prev) =>
      prev.map((s) => {
        if (s.sessionId !== sid) return s;
        const cur = s.detectedPorts?.[info.containerPort];
        if (cur && cur.url === info.url && cur.needsHostFlag === info.needsHostFlag) {
          return s;
        }
        return {
          ...s,
          detectedPorts: {
            ...(s.detectedPorts || {}),
            [info.containerPort]: info,
          },
        };
      })
    );
  }, []);

  const handleExit = useCallback((sid, code) => {
    setSessions((prev) =>
      prev.map((s) =>
        s.sessionId === sid
          ? { ...s, status: 'exited', statusMessage: `Exited (code ${code})` }
          : s
      )
    );
  }, []);

  const handleOpenLivePort = useCallback(
    async (p) => {
      if (!workspaceId || !p?.containerPort) return;
      if (p.url) {
        window.open(p.url, '_blank', 'noopener,noreferrer');
        return;
      }
      const unifiedUrl = `/api/v1/workspaces/${workspaceId}/live/${p.containerPort}/`;
      try {
        await api.createLivePortSession(workspaceId, p.containerPort);
        window.open(unifiedUrl, '_blank', 'noopener,noreferrer');
      } catch {
        // Live session endpoint unreachable and no direct forwarded port available
      }
    },
    [workspaceId]
  );

  const handleKillSession = useCallback(
    async (sid, e) => {
      e?.stopPropagation();
      handlesRef.current[sid]?.kill?.();
      try {
        await api.killPtyTerminalSession(workspaceId, sid);
      } catch {
        // Ignore if container already gone
      }
      setSessions((prev) => {
        const next = prev.filter((s) => s.sessionId !== sid);
        setActiveSessionId((cur) => {
          if (cur !== sid) return cur;
          return next.length > 0 ? next[next.length - 1].sessionId : null;
        });
        return next;
      });
    },
    [workspaceId]
  );

  const activeSession = sessions.find((s) => s.sessionId === activeSessionId) || null;
  const activeStatus = activeSession?.status || 'idle';

  const statusMeta =
    activeStatus === 'connected'
      ? { dot: 'bg-emerald-500', text: 'text-emerald-400', label: 'Ready' }
      : activeStatus === 'starting'
        ? { dot: 'bg-amber-400 animate-pulse', text: 'text-amber-300', label: 'Starting' }
        : activeStatus === 'unavailable'
          ? { dot: 'bg-rose-500', text: 'text-rose-400', label: 'Docker Offline' }
          : activeStatus === 'exited'
            ? { dot: 'bg-slate-400', text: 'text-slate-400', label: 'Exited' }
            : activeStatus === 'disconnected'
              ? { dot: 'bg-amber-500', text: 'text-amber-400', label: 'Disconnected' }
              : { dot: 'bg-slate-500', text: 'text-slate-400', label: 'Idle' };

  return (
    <div className="flex h-full min-h-0 flex-col bg-slate-950 text-slate-200 border-t border-slate-700/80">
      {/* Terminal header bar */}
      {showRuntimeMenu && (
        <div
          ref={menuRef}
          style={{
            ...(menuPos.top !== null ? { top: menuPos.top } : {}),
            ...(menuPos.bottom !== null ? { bottom: menuPos.bottom } : {}),
            left: menuPos.left,
          }}
          className="fixed z-50 w-56 rounded-lg border border-slate-700 bg-slate-900 shadow-2xl py-1 text-[11px]"
        >
          <div className="px-2.5 py-1 text-[10px] font-semibold uppercase tracking-wide text-slate-400">
            New Docker Terminal
          </div>
          <label className="flex items-center justify-between gap-2 px-2.5 py-1.5 border-b border-slate-800 cursor-pointer hover:bg-slate-800/70">
            <span className="inline-flex items-center gap-1.5 text-slate-300">
              <Globe className="h-3 w-3 text-sky-400" />
              Enable Internet
            </span>
            <input
              type="checkbox"
              checked={allowNetwork}
              onChange={(e) => setAllowNetwork(e.target.checked)}
              className="accent-violet-600"
            />
          </label>
          <div className="max-h-56 overflow-y-auto py-0.5">
            {runtimes.map((rt) => (
              <button
                key={rt.id}
                type="button"
                onClick={() => {
                  setSelectedRuntime(rt.id);
                  addSession(rt.id, allowNetwork);
                }}
                className="flex w-full items-center justify-between px-2.5 py-1.5 text-left text-slate-200 hover:bg-violet-600 hover:text-white"
              >
                <span className="truncate">{rt.label}</span>
                {rt.image_status === 'missing' && (
                  <span className="text-[9px] text-amber-300">not pulled</span>
                )}
              </button>
            ))}
          </div>
        </div>
      )}
      <div className="flex items-center justify-between gap-2 border-b border-slate-800 bg-slate-900 px-2 py-1 shrink-0">
        <div className="flex items-center gap-1 min-w-0 overflow-x-auto">
          {sessions.map((s) => {
            const isAct = s.sessionId === activeSessionId;
            return (
              <div
                key={s.sessionId}
                onClick={() => setActiveSessionId(s.sessionId)}
                title={`${s.runtime} (${s.allowNetwork ? 'Network ON' : 'Isolated / No Network'})`}
                className={`group flex items-center gap-1.5 rounded-md px-2 py-1 text-[11px] font-mono cursor-pointer shrink-0 transition-colors ${
                  isAct
                    ? 'bg-violet-600 text-white font-semibold'
                    : 'bg-slate-800/80 text-slate-300 hover:bg-slate-700/80'
                }`}
              >
                <TerminalIcon className="h-3 w-3 shrink-0" />
                <span>{s.label}</span>
                {s.allowNetwork && (
                  <Globe
                    className={`h-2.5 w-2.5 ${isAct ? 'text-sky-200' : 'text-sky-400'}`}
                    title="Network enabled"
                  />
                )}
                <button
                  type="button"
                  onClick={(e) => handleKillSession(s.sessionId, e)}
                  aria-label={`Close ${s.label}`}
                  title="Close & remove container"
                  className={`rounded p-0.5 transition-colors ${
                    isAct ? 'hover:bg-violet-500/80' : 'opacity-60 hover:opacity-100 hover:bg-slate-600'
                  }`}
                >
                  <X className="h-2.5 w-2.5" />
                </button>
              </div>
            );
          })}

          {/* New terminal tab + runtime picker */}
          <div className="relative flex items-center shrink-0">
            <button
              type="button"
              onClick={() => addSession()}
              title={`New ${selectedRuntime} terminal`}
              className="inline-flex items-center rounded-l-md bg-slate-800 hover:bg-slate-700 px-1.5 py-1 text-[11px] text-slate-200"
            >
              <Plus className="h-3 w-3" />
            </button>
            <button
              ref={menuBtnRef}
              type="button"
              onClick={toggleRuntimeMenu}
              title="Choose runtime for new terminal"
              aria-label="Choose runtime"
              aria-expanded={showRuntimeMenu}
              className="inline-flex items-center rounded-r-md border-l border-slate-700 bg-slate-800 hover:bg-slate-700 px-1 py-1 text-[11px] text-slate-300"
            >
              <ChevronDown className="h-3 w-3" />
            </button>
          </div>

          <div
            className={`ml-2 inline-flex items-center gap-1.5 text-[10px] font-medium shrink-0 ${statusMeta.text}`}
            title={activeSession?.statusMessage || dockerReason || ''}
          >
            <span className={`h-1.5 w-1.5 rounded-full ${statusMeta.dot}`} />
            <span>{statusMeta.label}</span>
          </div>
          {activeSession && (
            <button
              type="button"
              onClick={() => setAllowNetwork((v) => !v)}
              title="Default internet setting for new terminal tabs"
              className={`ml-1 inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10px] font-medium shrink-0 border transition-colors ${
                allowNetwork
                  ? 'border-sky-700/70 bg-sky-950/60 text-sky-300'
                  : 'border-slate-700 bg-slate-800/80 text-slate-400'
              }`}
            >
              <Globe className="h-2.5 w-2.5" />
              <span>{allowNetwork ? 'Online' : 'Offline'}</span>
            </button>
          )}
          {activeSession &&
            Object.values(activeSession.detectedPorts || {}).map((p) => {
              const targetUrl =
                p.url || `/api/v1/workspaces/${workspaceId}/live/${p.containerPort}/`;
              return (
                <button
                  key={p.containerPort}
                  type="button"
                  onClick={() => handleOpenLivePort(p)}
                  title={
                    p.needsHostFlag
                      ? `Server bound to localhost only inside container — run with --host 0.0.0.0 (e.g. npm run dev -- --host 0.0.0.0) before opening ${targetUrl}`
                      : `Open preview → ${targetUrl}`
                  }
                  className={`ml-1 inline-flex items-center gap-1 rounded border px-1.5 py-0.5 text-[10px] font-mono shrink-0 ${
                    p.needsHostFlag
                      ? 'border-amber-600/70 bg-amber-950/60 hover:bg-amber-900/70 text-amber-300'
                      : 'border-emerald-700/70 bg-emerald-950/60 hover:bg-emerald-900/70 text-emerald-300'
                  }`}
                >
                  <span>{p.needsHostFlag ? `:${p.containerPort} (add --host)` : p.hostPort ? `:${p.hostPort}` : `:${p.containerPort}`}</span>
                  <ExternalLink className="h-2.5 w-2.5" />
                </button>
              );
            })}
        </div>

        {/* Right actions */}
        <div className="flex items-center gap-0.5 shrink-0">
          {activeSession && (activeStatus === 'disconnected' || activeStatus === 'exited' || activeStatus === 'unavailable') && (
            <button
              type="button"
              onClick={() => handlesRef.current[activeSession.sessionId]?.reconnect?.()}
              title="Reconnect / Restart terminal"
              className="inline-flex items-center gap-1 rounded px-1.5 py-1 text-[10px] text-amber-300 hover:bg-slate-800"
            >
              <RotateCcw className="h-3 w-3" />
              <span className="hidden sm:inline">Retry</span>
            </button>
          )}
          <button
            type="button"
            disabled={!activeSession}
            onClick={() => activeSession && handlesRef.current[activeSession.sessionId]?.clear?.()}
            title="Clear terminal"
            className="inline-flex items-center gap-1 rounded px-1.5 py-1 text-[10px] text-slate-300 hover:bg-slate-800 disabled:opacity-40"
          >
            <Eraser className="h-3 w-3" />
            <span className="hidden sm:inline">Clear</span>
          </button>
          <button
            type="button"
            onClick={onToggleMaximize}
            title={maximized ? 'Restore terminal height' : 'Maximize terminal'}
            className="inline-flex items-center rounded p-1 text-slate-300 hover:bg-slate-800"
          >
            {maximized ? <Minimize2 className="h-3.5 w-3.5" /> : <Maximize2 className="h-3.5 w-3.5" />}
          </button>
          <button
            type="button"
            disabled={!activeSession}
            onClick={(e) => activeSession && handleKillSession(activeSession.sessionId, e)}
            title="Kill active terminal & remove container"
            className="inline-flex items-center rounded p-1 text-rose-400 hover:bg-rose-950/60 hover:text-rose-300 disabled:opacity-40"
          >
            <Trash2 className="h-3.5 w-3.5" />
          </button>
          <button
            type="button"
            onClick={onClose}
            title="Hide terminal (keeps shell running)"
            className="inline-flex items-center rounded p-1 text-slate-400 hover:bg-slate-800 hover:text-white"
          >
            <X className="h-3.5 w-3.5" />
          </button>
        </div>
      </div>

      {/* Terminal body */}
      <div className="relative flex-1 min-h-0 overflow-hidden bg-slate-950">
        {sessions.length === 0 ? (
          <div className="flex h-full flex-col items-center justify-center gap-2 p-4 text-center text-slate-400">
            {hydratedWsId !== workspaceId ? (
              <>
                <Loader2 className="h-5 w-5 animate-spin text-violet-400" />
                <div className="text-xs">Preparing Docker terminal...</div>
              </>
            ) : (
              <>
                <TerminalIcon className="h-6 w-6 text-slate-500" />
                <div className="text-xs text-slate-300">
                  {dockerAvailable === false
                    ? dockerReason || 'Docker is not running. Start Docker Desktop to use the terminal.'
                    : 'No active terminal session.'}
                </div>
                <button
                  type="button"
                  onClick={() => addSession()}
                  className="inline-flex items-center gap-1.5 rounded-md bg-violet-600 hover:bg-violet-700 px-3 py-1.5 text-[11px] font-semibold text-white"
                >
                  <Plus className="h-3.5 w-3.5" />
                  New Terminal
                </button>
              </>
            )}
          </div>
        ) : (
          sessions.map((s) => (
            <TerminalPane
              key={s.sessionId}
              workspaceId={workspaceId}
              session={s}
              active={s.sessionId === activeSessionId}
              visible={visible}
              onStatusChange={handleStatusChange}
              onPortsChange={handlePortsChange}
              onDetectedUrl={handleDetectedUrl}
              onExit={handleExit}
              registerHandle={registerHandle}
            />
          ))
        )}
      </div>
    </div>
  );
}
