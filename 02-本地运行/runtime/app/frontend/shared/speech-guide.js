/**
 * Offline-capable Chinese Web Speech API helper for HeatShield Worker terminal.
 * Works natively in Chrome, Safari, and Edge without external TTS dependencies.
 */

let cachedZhVoice = null;

function pickZhVoice() {
  if (typeof window === 'undefined' || !('speechSynthesis' in window)) return null;
  const voices = window.speechSynthesis.getVoices() || [];
  if (!voices.length) return cachedZhVoice;
  const preferred = voices.find((v) => /zh[-_]?cn/i.test(v.lang) && /ting|xiaoxiao|yunxi|meijia|google|sinji|siri/i.test(v.name))
    || voices.find((v) => /zh[-_]?cn/i.test(v.lang))
    || voices.find((v) => /^zh/i.test(v.lang));
  cachedZhVoice = preferred || null;
  return cachedZhVoice;
}

if (typeof window !== 'undefined' && 'speechSynthesis' in window) {
  pickZhVoice();
  window.speechSynthesis.onvoiceschanged = () => {
    pickZhVoice();
  };
}

export function isSpeechSupported() {
  return typeof window !== 'undefined'
    && 'speechSynthesis' in window
    && typeof window.SpeechSynthesisUtterance === 'function';
}

export function stopSpeaking() {
  if (!isSpeechSupported()) return;
  try {
    window.speechSynthesis.cancel();
  } catch { /* ignore */ }
}

export function speakZh(text, { rate = 1.02, pitch = 1.0, onEnd = null } = {}) {
  const clean = String(text || '').replace(/\s+/g, ' ').trim();
  if (!clean || !isSpeechSupported()) {
    if (typeof onEnd === 'function') onEnd(false);
    return false;
  }
  try {
    window.speechSynthesis.cancel();
    const utter = new window.SpeechSynthesisUtterance(clean);
    utter.lang = 'zh-CN';
    utter.rate = rate;
    utter.pitch = pitch;
    const voice = pickZhVoice();
    if (voice) utter.voice = voice;
    if (typeof onEnd === 'function') {
      utter.onend = () => onEnd(true);
      utter.onerror = () => onEnd(false);
    }
    window.speechSynthesis.speak(utter);
    return true;
  } catch {
    if (typeof onEnd === 'function') onEnd(false);
    return false;
  }
}
