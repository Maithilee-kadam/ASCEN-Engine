/**
 * Lightweight, secret-redacting DevTools console logger for API requests,
 * responses, network errors, and WebSocket task/change events.
 *
 * Correlates frontend console logs, browser Network tab headers, and backend
 * terminal logs via a shared `X-Request-ID`.
 *
 * Enabled automatically in development. Override anytime in DevTools:
 *   localStorage.setItem('ascen_debug_logs', 'true')  // force on
 *   localStorage.setItem('ascen_debug_logs', 'false') // mute
 */

const SENSITIVE_KEY_RE =
  /(password|passphrase|token|access_token|refresh_token|api_key|apikey|secret|authorization|cookie|credential)/i;
const QUERY_SECRET_RE =
  /([?&](?:token|access_token|refresh_token|key|api_key|secret)=)[^&\s"'#]+/gi;
const BEARER_RE = /(Bearer\s+)[A-Za-z0-9\-_.=]+/gi;

const MAX_LOG_STRING = 500;
const MAX_DEPTH = 4;

export function isNetworkLoggingEnabled() {
  try {
    const override = window.localStorage?.getItem('ascen_debug_logs');
    if (override === 'true' || override === '1') return true;
    if (override === 'false' || override === '0') return false;
  } catch {
    // Ignore storage access errors
  }
  return Boolean(import.meta.env?.DEV);
}

export function createRequestId() {
  try {
    if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
      return crypto.randomUUID().slice(0, 8);
    }
  } catch {
    // Fallback below
  }
  return Math.random().toString(16).slice(2, 10).padEnd(8, '0');
}

export function redactUrl(url) {
  return String(url || '').replace(QUERY_SECRET_RE, '$1[REDACTED]');
}

export function redactForLog(value, depth = 0) {
  if (value === null || value === undefined) return value;
  if (typeof value === 'string') {
    const cleaned = value.replace(BEARER_RE, '$1[REDACTED]').replace(QUERY_SECRET_RE, '$1[REDACTED]');
    return cleaned.length > MAX_LOG_STRING
      ? `${cleaned.slice(0, MAX_LOG_STRING)}… (${cleaned.length} chars)`
      : cleaned;
  }
  if (typeof value === 'number' || typeof value === 'boolean') return value;
  if (typeof FormData !== 'undefined' && value instanceof FormData) {
    const summary = {};
    for (const [k, v] of value.entries()) {
      if (SENSITIVE_KEY_RE.test(k)) {
        summary[k] = '[REDACTED]';
      } else if (typeof File !== 'undefined' && v instanceof File) {
        summary[k] = `[File: ${v.name}, ${v.size} bytes]`;
      } else if (typeof Blob !== 'undefined' && v instanceof Blob) {
        summary[k] = `[Blob: ${v.type || 'binary'}, ${v.size} bytes]`;
      } else {
        summary[k] = redactForLog(v, depth + 1);
      }
    }
    return { _type: 'FormData', fields: summary };
  }
  if (typeof Blob !== 'undefined' && value instanceof Blob) {
    return `[Blob: ${value.type || 'binary'}, ${value.size} bytes]`;
  }
  if (depth >= MAX_DEPTH) return '[Object]';
  if (Array.isArray(value)) {
    const items = value.slice(0, 20).map((item) => redactForLog(item, depth + 1));
    if (value.length > 20) items.push(`… (+${value.length - 20} more)`);
    return items;
  }
  if (typeof value === 'object') {
    const out = {};
    const keys = Object.keys(value);
    for (const k of keys.slice(0, 40)) {
      out[k] = SENSITIVE_KEY_RE.test(k) ? '[REDACTED]' : redactForLog(value[k], depth + 1);
    }
    if (keys.length > 40) out._moreKeys = keys.length - 40;
    return out;
  }
  return String(value);
}

export function logApiRequest({ requestId, method = 'GET', url, body }) {
  if (!isNetworkLoggingEnabled()) return;
  const safeUrl = redactUrl(url);
  const label = `[API ->] req=${requestId} ${method.toUpperCase()} ${safeUrl}`;
  if (body !== undefined) {
    console.debug(label, redactForLog(body));
  } else {
    console.debug(label);
  }
}

export function logApiResponse({
  requestId,
  method = 'GET',
  url,
  status,
  durationMs,
  data,
  serverRequestId,
  retried = false,
}) {
  if (!isNetworkLoggingEnabled()) return;
  const safeUrl = redactUrl(url);
  const reqLabel =
    serverRequestId && serverRequestId !== requestId
      ? `${requestId}/${serverRequestId}`
      : requestId;
  const retryTag = retried ? ' (retried)' : '';
  const header = `[API <-] req=${reqLabel} ${method.toUpperCase()} ${safeUrl} status=${status} duration=${durationMs}ms${retryTag}`;
  const logFn = status >= 500 ? console.error : status >= 400 ? console.warn : console.info;

  if (data !== undefined && data !== null) {
    logFn(header, redactForLog(data));
  } else {
    logFn(header);
  }
}

export function logApiError({ requestId, method = 'GET', url, durationMs, error }) {
  if (!isNetworkLoggingEnabled()) return;
  const safeUrl = redactUrl(url);
  const isAbort = error?.name === 'AbortError';
  const fn = isAbort ? console.warn : console.error;
  fn(
    `[API !!] req=${requestId} ${method.toUpperCase()} ${safeUrl} duration=${durationMs}ms ${
      isAbort ? 'aborted' : error?.message || 'network_error'
    }`
  );
}

export function logWsEvent({ event, data, detail }) {
  if (!isNetworkLoggingEnabled()) return;
  const label = `[WS] ${event}${detail ? ` (${detail})` : ''}`;
  if (data !== undefined) {
    console.info(label, redactForLog(data));
  } else {
    console.info(label);
  }
}
