import { useEffect, useRef, useState } from 'react';
import { usePrefs } from './i18n.jsx';

// --- icons (inline, drawn with the text color) -------------------------------

const PATHS = {
  logo: <path d="M4 18h16M6 14h12M8 10h8M10 6h4" />,
  library: <><rect x="3" y="5" width="18" height="14" rx="2" /><path d="m10 9 5 3-5 3V9Z" /></>,
  printer: <path d="M12 3 4 7.5v9L12 21l8-4.5v-9L12 3Zm0 9 8-4.5M12 12 4 7.5M12 12v9" />,
  activity: <path d="M3 12h4l3-7 4 14 3-7h4" />,
  settings: <><path d="M4 7h10m4 0h2M4 17h4m4 0h8" /><circle cx="16" cy="7" r="2" /><circle cx="10" cy="17" r="2" /></>,
  search: <><circle cx="11" cy="11" r="7" /><path d="m20 20-3.5-3.5" /></>,
  download: <path d="M12 4v11m0 0-4-4m4 4 4-4M5 20h14" />,
  check: <path d="m5 12 5 5 9-10" />,
  plus: <path d="M12 5v14M5 12h14" />,
  close: <path d="m6 6 12 12M18 6 6 18" />,
  alert: <path d="M12 4 3 20h18L12 4Zm0 6v4m0 3v.5" />,
  play: <path d="m9 6 9 6-9 6V6Z" />,
  sun: <><circle cx="12" cy="12" r="4" /><path d="M12 3v2m0 14v2M3 12h2m14 0h2M5.6 5.6 7 7m10 10 1.4 1.4M5.6 18.4 7 17M17 7l1.4-1.4" /></>,
  moon: <path d="M20 14.5A8 8 0 0 1 9.5 4a8 8 0 1 0 10.5 10.5Z" />,
  trash: <path d="M5 7h14M10 7V4h4v3m-7 0 1 13h8l1-13" />,
  logout: <path d="M10 5H5v14h5m4-3 4-4-4-4m4 4H9" />,
  bell: <path d="M6 16v-5a6 6 0 1 1 12 0v5l2 2H4l2-2Zm4 5a2 2 0 0 0 4 0" />,
};

export function Icon({ name, size = 18, strokeWidth = 1.8 }) {
  return (
    <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor"
      strokeWidth={strokeWidth} strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      {PATHS[name]}
    </svg>
  );
}

// --- small building blocks -------------------------------------------------------

export function Field({ label, hint, children }) {
  return (
    <label className="field">
      <span className="field-label">{label}</span>
      {children}
      {hint && <span className="field-hint">{hint}</span>}
    </label>
  );
}

/** On/off option with its explanation and, optionally, the command-line flag it stands for. */
export function Toggle({ checked, onChange, label, hint, flag, disabled }) {
  return (
    <div className={`toggle-row${disabled ? ' is-disabled' : ''}`}>
      <button type="button" role="switch" aria-checked={checked} aria-label={label} disabled={disabled}
        className="switch" onClick={() => onChange(!checked)}>
        <span className="switch-knob" />
      </button>
      <div className="toggle-text">
        <span className="toggle-label">{label}</span>
        {hint && <span className="field-hint">{hint}</span>}
        {flag && <code className="flag">{flag}</code>}
      </div>
    </div>
  );
}

export function Badge({ tone = 'neutral', children }) {
  return <span className={`badge badge-${tone}`}>{children}</span>;
}

export function Notice({ tone = 'warn', children }) {
  return (
    <div className={`notice notice-${tone}`} role={tone === 'error' ? 'alert' : 'status'}>
      <Icon name="alert" />
      <div>{children}</div>
    </div>
  );
}

export function Modal({ title, onClose, children, wide }) {
  const { t } = usePrefs();
  const ref = useRef(null);
  useEffect(() => {
    const onKey = (e) => { if (e.key === 'Escape') onClose(); };
    document.addEventListener('keydown', onKey);
    ref.current?.focus();
    return () => document.removeEventListener('keydown', onKey);
  }, [onClose]);
  return (
    <div className="modal-backdrop" onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}>
      <div className={`modal${wide ? ' modal-wide' : ''}`} role="dialog" aria-modal="true" aria-label={title}
        tabIndex={-1} ref={ref}>
        <div className="modal-head">
          <h2>{title}</h2>
          <button type="button" className="btn btn-icon" aria-label={t('close')} onClick={onClose}>
            <Icon name="close" />
          </button>
        </div>
        {children}
      </div>
    </div>
  );
}

export function LanguageSwitch() {
  const { lang, setLang, t } = usePrefs();
  return (
    <div className="seg" role="group" aria-label={t('language')}>
      <button type="button" aria-pressed={lang === 'de'} onClick={() => setLang('de')}>DE</button>
      <button type="button" aria-pressed={lang === 'en'} onClick={() => setLang('en')}>EN</button>
      <button type="button" aria-pressed={lang === 'he'} lang="he" onClick={() => setLang('he')}>עב</button>
    </div>
  );
}

export function ThemeButton() {
  const { dark, setTheme, t } = usePrefs();
  return (
    <button type="button" className="btn btn-icon btn-outline" aria-label={dark ? t('lightMode') : t('darkMode')}
      title={dark ? t('lightMode') : t('darkMode')} onClick={() => setTheme(dark ? 'light' : 'dark')}>
      <Icon name={dark ? 'sun' : 'moon'} />
    </button>
  );
}

// --- data helpers --------------------------------------------------------------

/** Calls load() now and then every `ms`; returns [data, reload]. */
export function usePolling(load, ms, deps = []) {
  const [data, setData] = useState(null);
  const saved = useRef(load);
  saved.current = load;
  const reload = useRef(() => {});
  useEffect(() => {
    let alive = true;
    const run = () => saved.current().then((d) => { if (alive) setData(d); }).catch(() => {});
    reload.current = run;
    run();
    const timer = setInterval(run, ms);
    return () => { alive = false; clearInterval(timer); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ms, ...deps]);
  return [data, () => reload.current()];
}

export function formatBytes(bytes) {
  if (bytes >= 1024 ** 3) return `${(bytes / 1024 ** 3).toFixed(1)} GB`;
  if (bytes >= 1024 ** 2) return `${(bytes / 1024 ** 2).toFixed(1)} MB`;
  return `${Math.max(1, Math.round(bytes / 1024))} KB`;
}

export function formatDuration(seconds) {
  if (seconds === null || seconds === undefined) return '';
  const total = Math.round(seconds);
  return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, '0')}`;
}

export function formatDate(iso, lang, withSeconds = false) {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return new Intl.DateTimeFormat(lang === 'he' ? 'he-IL' : lang === 'de' ? 'de-CH' : 'en-GB', {
    day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit',
    second: withSeconds ? '2-digit' : undefined,
  }).format(date);
}

/** What the UI shows for a printer's state. */
export function printerState(status) {
  if (!status?.mqtt_connected) return 'offline';
  if (['RUNNING', 'PREPARE', 'SLICING'].includes(status.state)) return 'printing';
  if (status.state === 'PAUSE') return 'paused';
  return 'idle';
}
