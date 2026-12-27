import { useEffect, useState } from 'react';
import { api } from '../api.js';
import { usePrefs } from '../i18n.jsx';
import { Field, Icon, LanguageSwitch, Notice, Toggle } from '../ui.jsx';
import { desktopEnabled, desktopSupported, setDesktopEnabled } from '../Notifications.jsx';

/** The three main options of the watcher; also used by the setup wizard. */
export function WatchToggles({ settings, set }) {
  const { t } = usePrefs();
  // Turning deletion on needs a confirmation; the server checks the same flag.
  const setDelete = (value) => {
    if (value && !window.confirm(t('optDeleteConfirm'))) return;
    if (value) set('confirm_delete_from_printer')(true);
    set('delete_from_printer')(value);
  };
  return (
    <>
      <Toggle checked={settings.save_all_events} onChange={set('save_all_events')}
        label={t('optSaveAll')} hint={t('optSaveAllHint')} flag="--save-all-events" />
      <Toggle checked={settings.delete_from_printer} onChange={setDelete}
        label={t('optDelete')} hint={t('optDeleteHint')} flag="off = --do-not-delete" />
      <Toggle checked={settings.catch_up} onChange={set('catch_up')}
        label={t('optCatchUp')} hint={t('optCatchUpHint')} />
      <Toggle checked={settings.convert} onChange={set('convert')}
        label={t('optConvert')} hint={t('optConvertHint')} flag="off = --no-make-streamable" />
    </>
  );
}

function PasswordForm() {
  const { t } = usePrefs();
  const [form, setForm] = useState({ current: '', new: '' });
  const [message, setMessage] = useState(null);  // {ok, text}

  const submit = async (e) => {
    e.preventDefault();
    if (form.new.length < 8) { setMessage({ ok: false, text: t('passwordShort') }); return; }
    try {
      await api.post('/api/account/password', form);
      setForm({ current: '', new: '' });
      setMessage({ ok: true, text: t('passwordChanged') });
    } catch (err) {
      setMessage({ ok: false, text: err.message });
    }
  };

  return (
    <form className="stack" onSubmit={submit}>
      <div className="form-grid">
        <Field label={t('currentPassword')}>
          <input className="input" type="password" autoComplete="current-password" required value={form.current}
            onChange={(e) => setForm({ ...form, current: e.target.value })} />
        </Field>
        <Field label={t('newPassword')}>
          <input className="input" type="password" autoComplete="new-password" required value={form.new}
            onChange={(e) => setForm({ ...form, new: e.target.value })} />
        </Field>
        <button type="submit" className="btn btn-outline">{t('changePassword')}</button>
      </div>
      {message && (message.ok
        ? <Notice tone="ok">{message.text}</Notice>
        : <p className="error-text" role="alert">{message.text}</p>)}
    </form>
  );
}

export default function Settings({ state, onLogout, controls }) {
  const { t, theme, setTheme } = usePrefs();
  const [settings, setSettings] = useState(null);
  const [savedAt, setSavedAt] = useState(0);
  const [error, setError] = useState('');
  const [dirty, setDirty] = useState(false);
  const [rescanned, setRescanned] = useState(false);
  const [telegram, setTelegram] = useState({ busy: false, result: null });
  const [desktop, setDesktop] = useState(desktopEnabled);
  const [desktopBlocked, setDesktopBlocked] = useState(false);

  const toggleDesktop = async (on) => {
    const now = await setDesktopEnabled(on);
    setDesktop(now);
    setDesktopBlocked(on && !now);  // the browser said no
  };

  useEffect(() => { api.get('/api/settings').then(setSettings).catch((e) => setError(e.message)); }, []);

  const set = (key) => (value) => { setDirty(true); setSettings((s) => ({ ...s, [key]: value })); };
  const setText = (key) => (e) => {
    if (key.startsWith('telegram_')) setTelegram({ busy: false, result: null });  // old check no longer applies
    set(key)(e.target.value);
  };

  // Checks the token and channel as typed, before they are saved.
  const checkTelegram = async () => {
    setTelegram({ busy: true, result: null });
    try {
      const result = await api.post('/api/telegram/test', {
        telegram_bot_token: settings.telegram_bot_token,
        telegram_channel_id: settings.telegram_channel_id,
      });
      setTelegram({ busy: false, result });
    } catch (err) {
      setTelegram({ busy: false, result: { ok: false, error: 'network', detail: err.message } });
    }
  };

  const removeToken = async () => {
    setError('');
    try {
      const saved = await api.put('/api/settings', { telegram_bot_token_clear: true });
      setSettings((s) => ({ ...s, telegram_bot_token: '', telegram_bot_token_set: saved.telegram_bot_token_set }));
      setTelegram({ busy: false, result: null });
    } catch (err) {
      setError(err.message);
    }
  };

  const save = async (e) => {
    e.preventDefault();
    setError('');
    try {
      setSettings(await api.put('/api/settings', settings));
      setDirty(false);
      setSavedAt(Date.now());
    } catch (err) {
      setError(err.message);
    }
  };

  const rescan = async () => {
    setRescanned(false);
    await api.post('/api/library/rescan').catch(() => {});
    setRescanned(true);
  };

  return (
    <>
      <header className="page-head">
        <h1>{t('settings')}</h1>
        {controls}
      </header>

      {settings && (
        <form className="card stack" onSubmit={save} style={{ gap: 20 }}>
          <div className="stack-sm">
            <h2>{t('watchOptions')}</h2>
            <p className="muted">{t('watchOptionsText')}</p>
          </div>
          <WatchToggles settings={settings} set={set} />
          <div className="stack" style={{ paddingInlineStart: 58 }}>
            <Toggle checked={settings.use_gpu} onChange={set('use_gpu')} disabled={!settings.convert}
              label={t('optGpu')} hint={t('optGpuHint')} flag="off = --no-gpu" />
            <Toggle checked={settings.upscale} onChange={set('upscale')} disabled={!settings.convert}
              label={t('optUpscale')} flag="--upscale" />
            <div style={{ maxWidth: 320, opacity: settings.convert ? 1 : 0.55 }}>
              <Field label={t('optSpeed')} hint={t('optSpeedHint')}>
                <input className="input" type="number" min="0.05" max="4" step="0.05" dir="ltr"
                  disabled={!settings.convert} value={settings.speed} onChange={setText('speed')} />
              </Field>
              <code className="flag" style={{ display: 'inline-block', marginTop: 6 }}>--speed</code>
            </div>
          </div>

          <div className="stack card-divider">
            <div className="stack-sm">
              <h2>{t('telegram')}</h2>
              <p className="muted">{t('telegramText')}</p>
            </div>
            <div className="form-grid">
              <Field label={t('botToken')} hint={settings.telegram_bot_token_set ? t('tokenSaved') : undefined}>
                <input className="input" type="password" autoComplete="off" dir="ltr"
                  placeholder={settings.telegram_bot_token_set ? '••••••••••••' : undefined}
                  value={settings.telegram_bot_token} onChange={setText('telegram_bot_token')} />
              </Field>
              <Field label={t('channelId')}>
                <input className="input" dir="ltr" placeholder="@my_channel"
                  value={settings.telegram_channel_id} onChange={setText('telegram_channel_id')} />
              </Field>
            </div>
            <div className="row">
              <button type="button" className="btn btn-outline" onClick={checkTelegram}
                disabled={telegram.busy || !(settings.telegram_bot_token.trim() || settings.telegram_bot_token_set)}>
                {telegram.busy ? t('testing') : t('checkConnection')}
              </button>
              {settings.telegram_bot_token_set && (
                <button type="button" className="btn btn-danger" onClick={removeToken}>{t('removeToken')}</button>
              )}
            </div>
            {telegram.result && (telegram.result.ok ? (
              <Notice tone="ok">
                {t('telegramBotOk', { bot: telegram.result.bot })}{' '}
                {telegram.result.chat ? t('telegramChatOk', { chat: telegram.result.chat }) : t('telegramNoChat')}
              </Notice>
            ) : (
              <Notice>
                {telegram.result.bot && <>{t('telegramBotOk', { bot: telegram.result.bot })} </>}
                {t(`telegramError_${telegram.result.error}`)}
                {telegram.result.error === 'network' && telegram.result.detail && <> ({telegram.result.detail})</>}
              </Notice>
            ))}
            <Toggle checked={settings.keep_after_upload} onChange={set('keep_after_upload')}
              label={t('optKeep')} hint={t('optKeepHint')} flag="--keep-after-upload" />
          </div>

          <div className="row card-divider">
            <button type="submit" className="btn btn-primary" disabled={!dirty}>{t('saveOptions')}</button>
            {!dirty && savedAt > 0 && (
              <span className="tone-ok row" style={{ gap: 6 }} role="status"><Icon name="check" strokeWidth={2.4} />{t('saved')}</span>
            )}
            {error && <span className="error-text" role="alert">{error}</span>}
          </div>
        </form>
      )}

      <section className="card stack">
        <h2>{t('appearance')}</h2>
        <div className="form-grid" style={{ alignItems: 'start' }}>
          <Field label={t('theme')}>
            <select className="select" value={theme} onChange={(e) => setTheme(e.target.value)}>
              <option value="light">{t('themeLight')}</option>
              <option value="dark">{t('themeDark')}</option>
              <option value="system">{t('themeSystem')}</option>
            </select>
          </Field>
          <div className="field">
            <span className="field-label">{t('language')}</span>
            <div><LanguageSwitch /></div>
          </div>
        </div>
      </section>

      <section className="card stack">
        <div className="stack-sm">
          <h2>{t('notifications')}</h2>
          <p className="muted">{t('notificationsText')}</p>
        </div>
        {desktopSupported() ? (
          <Toggle checked={desktop} onChange={toggleDesktop}
            label={t('desktopNotifications')} hint={t('desktopNotificationsHint')} />
        ) : (
          <p className="muted">{t('desktopUnsupported')}</p>
        )}
        {desktopBlocked && <Notice>{t('desktopBlocked')}</Notice>}
      </section>

      <section className="card stack">
        <h2>{t('libraryFolder')}</h2>
        <p className="muted">{t('libraryFolderText', { dir: state.videos_dir })}</p>
        <div className="row">
          <button type="button" className="btn btn-outline" onClick={rescan}>{t('rescan')}</button>
          {rescanned && <span className="tone-ok" role="status">{t('rescanDone')}</span>}
        </div>
      </section>

      <section className="card stack">
        <div className="spread">
          <div className="stack-sm">
            <h2>{t('account')}</h2>
            <span className="muted">{t('loggedInAs', { name: state.user.username })}</span>
          </div>
          <button type="button" className="btn btn-outline" onClick={onLogout}>
            <Icon name="logout" />{t('logout')}
          </button>
        </div>
        <PasswordForm />
      </section>
    </>
  );
}
