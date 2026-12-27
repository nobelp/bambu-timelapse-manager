import { useState } from 'react';
import { api } from '../api.js';
import { usePrefs } from '../i18n.jsx';
import { Badge, Field, Icon, Modal, Notice, printerState } from '../ui.jsx';

/**
 * Result of "Test connection": what worked, what did not, and what to do about it.
 * `compact` leaves out the explanations, for places that already show them (the printer card).
 */
export function ProbeResult({ probe, compact = false }) {
  const { t } = usePrefs();
  if (!probe) return null;
  return (
    <div className="stack-sm">
      <div className="chips">
        <Badge tone={probe.mqtt ? 'ok' : 'warn'}>{probe.mqtt ? t('statusOk') : t('statusFail')}</Badge>
        <Badge tone={probe.ftp ? 'ok' : 'warn'}>
          {probe.ftp
            ? t(probe.videos_internal != null ? 'filesUsb' : 'filesOk', { n: probe.videos })
            : t('filesFail')}
        </Badge>
        {probe.videos_internal != null && (
          <Badge tone="ok">{t('filesInternal', { n: probe.videos_internal })}</Badge>
        )}
        {probe.model && !compact && <Badge>{probe.model}</Badge>}
      </div>
      {!probe.mqtt && <Notice>{probe.mqtt_error} {t('restartHint')}</Notice>}
      {!compact && probe.mqtt && !probe.ftp && <Notice>{t('filesFailHelp')}</Notice>}
      {!compact && probe.timelapse === false && <Notice tone="info">{t('timelapseOff')}</Notice>}
    </div>
  );
}

function PrinterForm({ printer, onClose, onSaved }) {
  const { t } = usePrefs();
  const editing = Boolean(printer);
  const [form, setForm] = useState({ name: printer?.name || '', ip: printer?.ip || '', access_code: '' });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [probe, setProbe] = useState(null);
  const set = (key) => (e) => setForm((f) => ({ ...f, [key]: e.target.value }));

  const submit = async (e, force = false) => {
    e?.preventDefault();
    setBusy(true);
    setError('');
    try {
      if (editing) await api.put(`/api/printers/${printer.id}`, form);
      else await api.post('/api/printers', { ...form, force });
      onSaved();
      onClose();
    } catch (err) {
      setError(err.message);
      setProbe(err.detail?.probe || null);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal title={editing ? t('editPrinter') : t('addPrinter')} onClose={onClose}>
      <form className="stack" onSubmit={submit}>
        <Field label={t('printerName')}>
          <input className="input" value={form.name} onChange={set('name')} required autoFocus
            placeholder={t('printerNamePlaceholder')} />
        </Field>
        <Field label={t('ipAddress')}>
          <input className="input" value={form.ip} onChange={set('ip')} required placeholder="192.168.1.20" dir="ltr" />
        </Field>
        <Field label={t('accessCode')} hint={editing ? t('accessCodeKeep') : undefined}>
          <input className="input" type="password" value={form.access_code} onChange={set('access_code')}
            required={!editing} autoComplete="off" dir="ltr" placeholder={editing ? '••••••••' : undefined} />
        </Field>
        {error && !probe && <p className="error-text" role="alert">{error}</p>}
        <ProbeResult probe={probe} />
        <div className="row row-end">
          <button type="button" className="btn btn-outline" onClick={onClose}>{t('cancel')}</button>
          {probe && !probe.mqtt && (
            <button type="button" className="btn btn-outline" disabled={busy} onClick={() => submit(null, true)}>
              {t('addAnyway')}
            </button>
          )}
          <button type="submit" className="btn btn-primary" disabled={busy}>
            {busy ? t('testing') : editing ? t('save') : t('testAndAdd')}
          </button>
        </div>
      </form>
    </Modal>
  );
}

function PrinterCard({ printer, onEdit, onChanged }) {
  const { t } = usePrefs();
  const [probe, setProbe] = useState(null);
  const [testing, setTesting] = useState(false);
  const status = printer.status;
  const state = printerState(status);
  const stateTone = { printing: 'accent', paused: 'warn', idle: 'neutral', offline: 'warn' }[state];
  const stateText = { printing: 'statePrinting', paused: 'statePaused', idle: 'stateIdle', offline: 'stateOffline' }[state];
  const active = state === 'printing' || state === 'paused';

  const test = async () => {
    setTesting(true);
    setProbe(null);
    try {
      setProbe(await api.post('/api/printers/test', { id: printer.id }));
    } catch (err) {
      setProbe({ mqtt: false, ftp: false, mqtt_error: err.message });
    } finally {
      setTesting(false);
      onChanged();
    }
  };

  // Deletes from the internal storage: preview first, then the same number must be confirmed.
  const [cleanup, setCleanup] = useState(null);
  const [cleaning, setCleaning] = useState(false);
  // One video at a time: the list comes from the same preview, each delete is confirmed and checked by the server.
  const [oneFiles, setOneFiles] = useState(null);
  const loadOneFiles = async () => {
    setCleaning(true);
    setCleanup(null);
    try {
      const preview = await api.get(`/api/printers/${printer.id}/internal-delete`);
      setOneFiles(preview.files || []);
    } catch (err) {
      setCleanup({ kind: 'error', message: t('internalDeleteFailed') });
    } finally {
      setCleaning(false);
    }
  };
  const deleteOne = async (file) => {
    if (!window.confirm(t('internalDeleteOneConfirm', { name: file.name }))) return;
    setCleaning(true);
    try {
      await api.post(`/api/printers/${printer.id}/internal-delete-one`, { path: file.path, count: 1 });
      setCleanup({ kind: 'done', deleted: [file.name], errors: [] });
      setOneFiles((list) => (list || []).filter((f) => f.path !== file.path));
    } catch (err) {
      setCleanup({ kind: 'error', message: t('internalDeleteFailed') });
    } finally {
      setCleaning(false);
      onChanged();
    }
  };
  const internalDelete = async () => {
    setCleaning(true);
    setCleanup(null);
    try {
      const preview = await api.get(`/api/printers/${printer.id}/internal-delete`);
      if (preview.count === 0) {
        setCleanup({ kind: 'none', skipped: preview.skipped });
        return;
      }
      const names = preview.names.slice(0, 10).join('\n');
      const more = preview.names.length > 10 ? `\n… ${preview.names.length - 10}` : '';
      if (!window.confirm(`${t('internalDeleteConfirm', { n: preview.count })}\n\n${names}${more}`)) {
        setCleanup({ kind: 'cancelled' });
        return;
      }
      const result = await api.post(`/api/printers/${printer.id}/internal-delete`, { count: preview.count });
      setCleanup({ kind: 'done', ...result });
    } catch (err) {
      setCleanup({ kind: 'error', message: err.status === 409 ? t('internalDeleteChanged') : t('internalDeleteFailed') });
    } finally {
      setCleaning(false);
      onChanged();
    }
  };

  const remove = async () => {
    if (!window.confirm(t('removePrinterConfirm', { name: printer.name }))) return;
    await api.del(`/api/printers/${printer.id}`);
    onChanged();
  };

  const importAll = async () => {
    const settings = await api.get('/api/settings');
    let text = t('importConfirm', { n: onPrinter });
    if (settings.delete_from_printer) text += `\n\n${t('importConfirmDelete')}`;
    if (!window.confirm(text)) return;
    await api.post(`/api/printers/${printer.id}/import`).catch(() => {});
    onChanged();
  };

  // Videos on the USB storage plus, on printers that have it, the internal storage.
  const onPrinter = (status.videos_on_printer ?? 0) + (status.videos_internal ?? 0);

  const fileAccess = status.ftp_ok === true ? ['working', 'tone-ok']
    : status.file_backup ? ['backupChannel', 'tone-ok']
      : status.ftp_ok === false ? ['noAnswer', 'tone-warn'] : ['checking', ''];
  const timelapse = status.timelapse === true ? 'on' : status.timelapse === false ? 'off' : 'unknown';
  const subtitle = [printer.model, printer.ip].filter(Boolean).join(', ');

  return (
    <article className="card printer-card">
      <div className="spread" style={{ alignItems: 'flex-start', flexWrap: 'nowrap' }}>
        <div>
          <h2 className="wrap-anywhere" style={{ fontSize: 20 }}>{printer.name}</h2>
          <span className="muted" dir="ltr">{subtitle}</span>
        </div>
        <Badge tone={stateTone}>{t(stateText)}</Badge>
      </div>

      {active && (
        <div className="stack-sm">
          <div className="spread" style={{ flexWrap: 'nowrap', alignItems: 'baseline' }}>
            <strong className="wrap-anywhere" style={{ fontWeight: 500 }}>{status.print_name}</strong>
            <span className="muted" style={{ whiteSpace: 'nowrap' }}>
              {t('percentLeft', { percent: status.percent ?? 0, minutes: status.remaining_minutes ?? '?' })}
            </span>
          </div>
          <div className="progress" role="progressbar" aria-label={status.print_name || t('statePrinting')}
            aria-valuenow={status.percent ?? 0} aria-valuemin={0} aria-valuemax={100}>
            <div style={{ width: `${status.percent ?? 0}%` }} />
          </div>
          <span className="field-hint">{status.timelapse === false ? t('willNotSave') : t('willSave')}</span>
        </div>
      )}

      {status.ftp_ok === false && (status.file_backup
        ? <Notice tone="info">{t('filesBackupHelp')}</Notice>
        : <Notice>{t('filesFailHelp')}</Notice>)}
      {status.timelapse === false && !active && <Notice tone="info">{t('timelapseOff')}</Notice>}

      <dl className="facts">
        <div>
          <dt>{t('statusConnection')}</dt>
          <dd className={status.mqtt_connected ? 'tone-ok' : 'tone-warn'}>
            {status.mqtt_connected ? t('connected') : t('notConnected')}
          </dd>
        </div>
        <div><dt>{t('fileAccess')}</dt><dd className={fileAccess[1]}>{t(fileAccess[0])}</dd></div>
        <div><dt>{t('timelapseOnPrinter')}</dt><dd>{t(timelapse)}</dd></div>
        <div>
          <dt>{t('videos')}</dt>
          <dd>
            {status.videos_internal != null
              ? t('savedUsbInternal', { saved: printer.saved_videos, remote: status.videos_on_printer ?? '?', internal: status.videos_internal })
              : status.videos_on_printer != null
                ? t('savedAndOnPrinter', { saved: printer.saved_videos, remote: status.videos_on_printer })
                : t('savedOnly', { saved: printer.saved_videos })}
          </dd>
        </div>
      </dl>

      {cleanup && (
        <div className="stack-sm">
          {cleanup.kind === 'none' && <Notice tone="info">{t('internalDeleteNone')}</Notice>}
          {cleanup.kind === 'cancelled' && <Notice tone="info">{t('internalDeleteCancelled')}</Notice>}
          {cleanup.kind === 'error' && <Notice>{cleanup.message}</Notice>}
          {cleanup.kind === 'done' && (
            <>
              <Notice tone="info">{t('internalDeleteDone', { n: cleanup.deleted.length })}</Notice>
              {cleanup.errors.length > 0 && (
                <Notice>
                  {t('internalDeleteErrors')}
                  <ul>{cleanup.errors.map((e) => <li key={e.name}>{e.name}: {t('internalReason_' + e.reason)}</li>)}</ul>
                </Notice>
              )}
            </>
          )}
        </div>
      )}

      {/* The explanations are already shown above, from the printer's live status. */}
      <ProbeResult probe={probe} compact />

      <div className="row card-divider">
        {status.importing ? (
          <button type="button" className="btn btn-accent" disabled>{t('importing')}</button>
        ) : onPrinter > 0 && (
          <button type="button" className="btn btn-accent" onClick={importAll}>
            {t('importOld', { n: onPrinter })}
          </button>
        )}
        <button type="button" className="btn btn-outline" onClick={internalDelete} disabled={cleaning}>
          {cleaning ? t('testing') : t('internalDeleteButton')}
        </button>
        <button type="button" className="btn btn-outline" onClick={loadOneFiles} disabled={cleaning}>
          {t('internalDeleteOneButton')}
        </button>
        {oneFiles && (
          <ul>
            {oneFiles.map((f) => (
              <li key={f.path}>
                {f.name}{' '}
                <button type="button" className="btn btn-outline" onClick={() => deleteOne(f)} disabled={cleaning}>
                  {t('internalDeleteOneButton')}
                </button>
              </li>
            ))}
          </ul>
        )}
        <button type="button" className="btn btn-outline" onClick={test} disabled={testing}>
          {testing ? t('testing') : t('testAll')}
        </button>
        <button type="button" className="btn btn-outline" onClick={onEdit}>{t('edit')}</button>
        <button type="button" className="btn btn-danger" onClick={remove}>{t('remove')}</button>
      </div>
    </article>
  );
}

export default function Printers({ printers, printersLoaded, reloadPrinters, controls }) {
  const { t } = usePrefs();
  const [form, setForm] = useState(null);  // null | 'new' | printer being edited

  return (
    <>
      <header className="page-head">
        <div className="page-title">
          <h1>{t('printers')}</h1>
          <span className="muted">{t('printersCount', { n: printers.length })}</span>
        </div>
        <div className="row">
          {controls}
          <button type="button" className="btn btn-primary" onClick={() => setForm('new')}>
            <Icon name="plus" strokeWidth={2.2} />{t('addPrinter')}
          </button>
        </div>
      </header>

      {printersLoaded && printers.length === 0 && (
        <div className="card empty">
          <h2>{t('noPrintersTitle')}</h2>
          <p>{t('noPrintersText')}</p>
        </div>
      )}

      <div className="printer-grid">
        {printers.map((printer) => (
          <PrinterCard key={printer.id} printer={printer} onEdit={() => setForm(printer)} onChanged={reloadPrinters} />
        ))}
      </div>

      {form && (
        <PrinterForm printer={form === 'new' ? null : form} onClose={() => setForm(null)} onSaved={reloadPrinters} />
      )}
    </>
  );
}
