// Coordinates audio playback and microphone recording so multiple TTS players
// never overlap and starting voice recording immediately stops active speech playback.
// Also maintains a shared AudioContext unlocked synchronously on user gesture so
// playback works reliably even when TTS generation takes longer than 5 seconds.

let activeStopPlayback = null;
let activeOwnerId = null;
let sharedAudioCtx = null;

export function getAudioContext() {
  if (typeof window === 'undefined') return null;
  const Ctx = window.AudioContext || window.webkitAudioContext;
  if (!Ctx) return null;
  if (!sharedAudioCtx || sharedAudioCtx.state === 'closed') {
    sharedAudioCtx = new Ctx();
  }
  return sharedAudioCtx;
}

/**
 * Call synchronously inside a click handler BEFORE awaiting network requests
 * so browsers keep audio output unlocked for the synthesized response.
 */
export function unlockAudioContext() {
  try {
    const ctx = getAudioContext();
    if (ctx && ctx.state === 'suspended') {
      const p = ctx.resume();
      if (p && typeof p.catch === 'function') p.catch(() => {});
    }
    return ctx;
  } catch {
    return null;
  }
}

export function claimAudioPlayback(ownerId, stopFn) {
  if (activeStopPlayback && activeOwnerId !== ownerId) {
    try {
      activeStopPlayback();
    } catch {
      // ignore cleanup errors
    }
  }
  activeOwnerId = ownerId;
  activeStopPlayback = stopFn;
}

export function releaseAudioPlayback(ownerId) {
  if (activeOwnerId === ownerId) {
    activeOwnerId = null;
    activeStopPlayback = null;
  }
}

export function stopAllAudioPlayback() {
  if (activeStopPlayback) {
    try {
      activeStopPlayback();
    } catch {
      // ignore cleanup errors
    }
    activeOwnerId = null;
    activeStopPlayback = null;
  }
}
