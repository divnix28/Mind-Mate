/**
 * Mind-Mate: Digital Mental Health Risk Screening System
 * Common Utilities & Dynamic Routing Helpers
 */

/**
 * Dynamically resolves WebSocket URL using window.location.host
 * NEVER hardcodes localhost or 127.0.0.1
 * @param {string} path - E.g. '/ws/student/1' or '/ws/counselor/1'
 * @returns {string} - Full WebSocket URL
 */
function getWebSocketUrl(path) {
  const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  const cleanPath = path.startsWith('/') ? path : `/${path}`;
  return `${protocol}//${window.location.host}${cleanPath}`;
}

/**
 * Escapes HTML characters to prevent XSS attacks
 * @param {string} str - Raw text
 * @returns {string} - Safe escaped text
 */
function escapeHTML(str) {
  if (str === null || str === undefined) return '';
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

/**
 * Sanitizes a phone number strictly for use inside a tel: href attribute
 * @param {string} phone - Raw phone string
 * @returns {string} - Safe tel: URI target (empty if invalid)
 */
function sanitizePhoneForTel(phone) {
  if (!phone) return '';
  const cleaned = String(phone).replace(/[^0-9+*#\-]/g, '');
  return cleaned.length >= 3 ? cleaned : '';
}

/**
 * Formats scrubbed PII tags (e.g. [HOSTEL_BLOCK], [PERSON], [PHONE_NUMBER])
 * into high-visibility privacy badges
 * @param {string} text - Message text
 * @returns {string} - Sanitized HTML with highlighted PII tags
 */
function highlightPIITags(text) {
  if (!text) return '';
  const escaped = escapeHTML(text);
  // Match tokens like [HOSTEL_BLOCK], [PERSON] or sequences of asterisks *****
  return escaped
    .replace(/\[([A-Z0-9_\-\s]{2,30})\]/g, () => {
      return `<span class="pii-tag" title="Anonymized">*****</span>`;
    })
    .replace(/\*{4,}/g, () => {
      return `<span class="pii-tag" title="Anonymized">*****</span>`;
    });
}

/**
 * Formats a timestamp into human-readable 12-hour format (e.g. "03:45 PM")
 * @param {Date|string|number} dateInput
 * @returns {string}
 */
function formatTime(dateInput = new Date()) {
  const date = new Date(dateInput);
  return date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
}

/**
 * Plays a subtle tone using the Web Audio API for escalation/emergency alerts
 * @param {'alert'|'sos'} type
 */
function playAudioAlert(type = 'alert') {
  try {
    if (type === 'chime') return; // Message arrival tones disabled
    const AudioContext = window.AudioContext || window.webkitAudioContext;
    if (!AudioContext) return;
    const ctx = new AudioContext();

    if (type === 'alert') {
      // Calm two-note escalation cue
      const now = ctx.currentTime;
      [392.0, 329.63].forEach((freq, i) => {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = 'sine';
        const start = now + i * 0.16;
        osc.frequency.setValueAtTime(freq, start);
        gain.gain.setValueAtTime(0.0001, start);
        gain.gain.linearRampToValueAtTime(0.04, start + 0.025);
        gain.gain.exponentialRampToValueAtTime(0.0001, start + 0.26);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(start);
        osc.stop(start + 0.28);
      });
    } else if (type === 'sos') {
      // Distinct emergency alert (softer waveform than sawtooth)
      const now = ctx.currentTime;
      for (let i = 0; i < 3; i++) {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = 'triangle';
        const start = now + i * 0.28;
        osc.frequency.setValueAtTime(659.25, start);
        osc.frequency.linearRampToValueAtTime(493.88, start + 0.2);
        gain.gain.setValueAtTime(0.0001, start);
        gain.gain.linearRampToValueAtTime(0.09, start + 0.02);
        gain.gain.exponentialRampToValueAtTime(0.0001, start + 0.24);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(start);
        osc.stop(start + 0.25);
      }
    }
  } catch (e) {
    console.debug('Audio alert skipped:', e);
  }
}

/**
 * Toast Notification Dispatcher
 * @param {string} message
 * @param {'success'|'warning'|'danger'|'info'} type
 * @param {number} duration
 */
function showToast(message, type = 'info', duration = 4000) {
  let container = document.querySelector('.toast-container');
  if (!container) {
    container = document.createElement('div');
    container.className = 'toast-container';
    document.body.appendChild(container);
  }

  const toast = document.createElement('div');
  toast.className = `toast ${type}`;

  const iconMap = {
    success: '✅',
    warning: '⚠️',
    danger: '🚨',
    info: 'ℹ️'
  };

  toast.innerHTML = `
    <span>${iconMap[type] || 'ℹ️'}</span>
    <span style="flex:1;">${escapeHTML(message)}</span>
  `;

  container.appendChild(toast);

  setTimeout(() => {
    toast.style.opacity = '0';
    toast.style.transform = 'translateX(20px)';
    toast.style.transition = 'all 0.3s ease';
    setTimeout(() => toast.remove(), 300);
  }, duration);
}

/**
 * Copies plain text to user clipboard with toast feedback
 * @param {string} text
 * @param {string} label
 */
async function copyToClipboard(text, label = 'Copied to clipboard!') {
  try {
    await navigator.clipboard.writeText(text);
    showToast(label, 'success');
  } catch (err) {
    // Fallback
    const textarea = document.createElement('textarea');
    textarea.value = text;
    document.body.appendChild(textarea);
    textarea.select();
    document.execCommand('copy');
    textarea.remove();
    showToast(label, 'success');
  }
}
