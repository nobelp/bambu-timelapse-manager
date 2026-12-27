import { useEffect, useRef, useState } from 'react';
import { api } from './api.js';
import { usePrefs } from './i18n.jsx';
import { Icon, formatDate } from './ui.jsx';

const TONES = {
  video_saved: 'ok', file_access_restored: 'ok', import_finished: 'ok',
  print_ended: 'neutral', file_access_backup: 'neutral', video_missing: 'warn', file_access_failed: 'warn', import_failed: 'warn',
  internal_delete_kept: 'warn',
};

/** The text of a notification in the current language. */
export function notificationText(t, n) {
  const data = n.data || {};
  const vars = { name: data.name ?? '', count: data.count ?? 0, result: data.result ? t(data.result) : '',
    reason: data.reason ? t('internalReason_' + data.reason) : '' };
  const key = {
    video_saved: 'notifVideoSaved', print_ended: 'notifPrintEnded', video_missing: 'notifVideoMissing',
    file_access_failed: 'notifFileAccessFailed', file_access_restored: 'notifFileAccessRestored',
    file_access_backup: 'notifFileAccessBackup',
    import_finished: 'notifImportFinished', import_failed: 'notifImportFailed',
    internal_delete_kept: 'notifInternalDeleteKept',
  }[n.kind];
  return key ? t(key, vars) : n.kind;
}

// --- desktop notifications of the browser (optional, per browser) ------------

/** Browsers only allow these on https or on localhost. */
export const desktopSupported = () => 'Notification' in window && window.isSecureContext;

export function desktopEnabled() {
  try {
    return desktopSupported() && Notification.permission === 'granted' && localStorage.getItem('tlm_desktop') === '1';
  } catch { return false; }
}

/** Turn desktop notifications on or off; asks the browser for permission. Returns the new state. */
export async function setDesktopEnabled(on) {
  try {
    if (on && desktopSupported()) {
      const permission = Notification.permission === 'granted' ? 'granted' : await Notification.requestPermission();
      localStorage.setItem('tlm_desktop', permission === 'granted' ? '1' : '0');
    } else {
      localStorage.setItem('tlm_desktop', '0');
    }
  } catch { /* storage or permission not available */ }
  return desktopEnabled();
}

/**
 * Watches the notification list: returns the toasts to show for notifications
 * that arrived while the app is open, and sends them to the desktop if enabled.
 */
export function useNewNotifications(list) {
  const { t } = usePrefs();
  const lastSeen = useRef(null);
  const [toasts, setToasts] = useState([]);

  useEffect(() => {
    if (!list) return;
    const newest = list.items.length ? list.items[0].id : 0;
    if (lastSeen.current !== null && newest > lastSeen.current) {
      const fresh = list.items.filter((n) => n.id > lastSeen.current).reverse();
      setToasts((old) => [...old, ...fresh].slice(-4));
      if (desktopEnabled()) {
        fresh.forEach((n) => {
          try {
            new Notification(n.printer ? `${t('appName')} · ${n.printer}` : t('appName'),
              { body: notificationText(t, n), tag: `tlm-${n.id}` });
          } catch { /* the browser refused */ }
        });
      }
    }
    lastSeen.current = Math.max(newest, lastSeen.current ?? 0);
  }, [list, t]);

  const dismiss = (id) => setToasts((old) => old.filter((n) => n.id !== id));
  return [toasts, dismiss];
}

function Toast({ notification, onClose }) {
  const { t } = usePrefs();
  useEffect(() => {
    const timer = setTimeout(onClose, 8000);
    return () => clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  return (
    <div className={`toast toast-${TONES[notification.kind] || 'neutral'}`} role="status">
      <div className="toast-text">
        {notification.printer && <strong>{notification.printer}</strong>}
        <span>{notificationText(t, notification)}</span>
      </div>
      <button type="button" className="btn btn-icon btn-sm" aria-label={t('close')} onClick={onClose}>
        <Icon name="close" size={16} />
      </button>
    </div>
  );
}

export function ToastStack({ toasts, onDismiss }) {
  if (toasts.length === 0) return null;
  return (
    <div className="toast-stack">
      {toasts.map((n) => <Toast key={n.id} notification={n} onClose={() => onDismiss(n.id)} />)}
    </div>
  );
}

/** Bell button with the number of unread notifications and the list. */
export function NotificationBell({ list, onChanged }) {
  const { t, lang } = usePrefs();
  const [open, setOpen] = useState(false);
  const box = useRef(null);
  const unread = list?.unread ?? 0;
  const items = list?.items ?? [];

  useEffect(() => {
    if (!open) return undefined;
    const onDown = (e) => { if (!box.current?.contains(e.target)) setOpen(false); };
    const onKey = (e) => { if (e.key === 'Escape') setOpen(false); };
    document.addEventListener('mousedown', onDown);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onDown);
      document.removeEventListener('keydown', onKey);
    };
  }, [open]);

  const toggle = async () => {
    const opening = !open;
    setOpen(opening);
    if (opening && unread > 0) {
      await api.post('/api/notifications/read').catch(() => {});
      onChanged();
    }
  };

  const clear = async () => {
    await api.del('/api/notifications').catch(() => {});
    onChanged();
  };

  return (
    <div className="bell" ref={box}>
      <button type="button" className="btn btn-icon btn-outline" aria-expanded={open} onClick={toggle}
        aria-label={unread ? t('notificationsUnread', { n: unread }) : t('notifications')} title={t('notifications')}>
        <Icon name="bell" />
        {unread > 0 && <span className="bell-count" aria-hidden="true">{unread > 99 ? '99+' : unread}</span>}
      </button>
      {open && (
        <div className="notif-panel" role="dialog" aria-label={t('notifications')}>
          <div className="spread">
            <h2 style={{ fontSize: 16 }}>{t('notifications')}</h2>
            {items.length > 0 && (
              <button type="button" className="btn btn-ghost btn-sm" onClick={clear}>{t('clearAll')}</button>
            )}
          </div>
          {items.length === 0 && <p className="muted">{t('noNotifications')}</p>}
          <ul className="notif-list">
            {items.map((n) => (
              <li key={n.id} className={n.read ? '' : 'is-unread'}>
                <span className={`dot dot-${TONES[n.kind] || 'neutral'}`} />
                <div className="notif-body">
                  <span className="wrap-anywhere">{notificationText(t, n)}</span>
                  <span className="field-hint">
                    {n.printer && <>{n.printer} · </>}{formatDate(n.ts, lang)}
                  </span>
                </div>
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}
