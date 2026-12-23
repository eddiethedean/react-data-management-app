import React, { createContext, useCallback, useContext, useEffect, useId, useRef, useState, useSyncExternalStore } from 'react';

export const appMount = document.querySelector<HTMLMetaElement>('meta[name="app-mount"]')?.content || '';
const appName = document.title || 'Data Mover';

export function usePageTitle(title: string) {
  useEffect(() => { document.title = `${title} · ${appName}`; }, [title]);
}

/* Wording: every status, count and time on screen goes through these. */

const statusNames: Record<string, string> = {
  failed_needs_reconciliation: 'Needs review',
  completed_with_failures: 'Finished with failures',
  waiting_child: 'Waiting for transfer',
  cleanup_required: 'Needs cleanup',
};
const statusTones: Record<string, string[]> = {
  success: ['succeeded', 'success', 'connected', 'active', 'passed', 'accepted', 'verified', 'ready', 'resolved', 'removed', 'launched', 'completed', 'exact'],
  danger: ['failed', 'failure', 'failed_needs_reconciliation', 'completed_with_failures', 'rejected', 'error', 'denied', 'blocked', 'timed_out', 'invalid'],
  warning: ['pending', 'untested', 'uncertain', 'start_uncertain', 'cleanup_required', 'cleanup_pending', 'review_required', 'previewed', 'expired', 'stale'],
  active: ['queued', 'running', 'cancelling', 'validating', 'extracting', 'loading', 'verifying', 'starting', 'waiting_child'],
};

export function sentence(value: string) {
  const words = value.replace(/[._]+/g, ' ').trim();
  return words.charAt(0).toUpperCase() + words.slice(1);
}
export const statusLabel = (status: string) => statusNames[status] || sentence(status);
export function statusTone(status: string) {
  return Object.keys(statusTones).find(tone => statusTones[tone].includes(status)) || 'muted';
}
export function StatusPill({ status }: { status: string }) {
  return <span className={`status-pill status-${statusTone(status)}`}><i />{statusLabel(status)}</span>;
}

/** Row counts arrive as strings because they can exceed a safe integer. */
export function countLabel(count: number | string, singular: string, plural = `${singular}s`) {
  return `${/^\d+$/.test(String(count)) ? BigInt(count).toLocaleString() : count} ${String(count) === '1' ? singular : plural}`;
}

export function formatTime(value: string) {
  return new Date(value).toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' });
}
export function Time({ value }: { value: string }) {
  return <time dateTime={value} title={new Date(value).toLocaleString()}>{formatTime(value)}</time>;
}
export function durationLabel(start: string, end: string) {
  const seconds = Math.round((Date.parse(end) - Date.parse(start)) / 1000);
  if (!(seconds >= 1)) return 'under a second';
  if (seconds < 60) return countLabel(seconds, 'second');
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes} min ${seconds % 60} s`;
  return `${Math.floor(minutes / 60)} h ${minutes % 60} min`;
}

const providerNames: Record<string, string> = {
  postgres: 'PostgreSQL', databricks: 'Databricks', csv: 'CSV', mss: 'MSS', mcscop: 'MCS-COP',
};
export const providerName = (provider: string) => providerNames[provider] || provider.toUpperCase();

const accountEvents: Record<string, string> = {
  'auth.login': 'Signed in',
  'auth.federated': 'Signed in with your organization',
  'auth.session.created': 'New session started',
  'auth.session.refresh_duplicate': 'Session refreshed twice at once',
  'auth.session.refresh_duplicate_denied': 'Repeated session refresh refused',
  'auth.session.refresh_reuse': 'Old session token reused',
  'auth.session.revoked': 'Session signed out',
  'api_token.deleted': 'Connection deleted',
  'connection.settings.updated': 'Connection settings saved',
  'pipeline.csv_uploaded': 'CSV file uploaded',
  'pipeline.created': 'Pipeline created',
  'pipeline.updated': 'Pipeline changed',
  'pipeline.run_queued': 'Transfer queued',
  'pipeline.run.blocked': 'Transfer blocked',
  'pipeline.run.completed': 'Transfer succeeded',
  'pipeline.run.failed': 'Transfer failed',
  'pipeline.run.reconciliation_reviewed': 'Destination review recorded',
  'databricks.compute_start_requested': 'Databricks compute start requested',
  'databricks.compute_start_observation_cancelled': 'Databricks readiness checks stopped',
  'databricks.compute_start_observation_resumed': 'Databricks readiness checks resumed',
  'databricks.publication_target_released': 'Databricks table lock released',
  'admin.user.roles_changed': 'Team role changed',
  'admin.user.status_changed': 'Team access changed',
};
export const accountEventLabel = (eventType: string) => accountEvents[eventType] || sentence(eventType);

/** Names a browser from its user agent. The caller shows the full text on hover. */
export function browserName(userAgent: string) {
  const browser = [
    [/Edg\//, 'Edge'], [/OPR\//, 'Opera'], [/Firefox\//, 'Firefox'],
    [/Chrome\//, 'Chrome'], [/Version\/.*Safari\//, 'Safari'],
  ].find(([pattern]) => (pattern as RegExp).test(userAgent))?.[1] as string | undefined;
  const system = [
    [/Windows/, 'Windows'], [/iPhone|iPad/, 'iOS'], [/Mac OS X/, 'macOS'],
    [/Android/, 'Android'], [/CrOS/, 'ChromeOS'], [/Linux/, 'Linux'],
  ].find(([pattern]) => (pattern as RegExp).test(userAgent))?.[1] as string | undefined;
  if (browser && system) return `${browser} on ${system}`;
  return browser || system || userAgent.split(/[\s/]/, 1)[0] || 'Browser session';
}

/* Icons: one set, drawn on the same 24-unit grid with the same stroke. */

const icons = {
  pipelines: <><circle cx="5" cy="6" r="2.5" /><circle cx="19" cy="18" r="2.5" /><path d="M7.5 6H14a3 3 0 0 1 0 6h-4a3 3 0 0 0 0 6h6.5" /></>,
  connections: <><path d="M9 3v5M15 3v5M6 8h12v3a6 6 0 0 1-12 0zM12 17v4" /></>,
  account: <><circle cx="12" cy="8" r="4" /><path d="M4.5 20.5a7.5 7.5 0 0 1 15 0" /></>,
  team: <><circle cx="9" cy="8" r="3.5" /><path d="M2.5 20a6.5 6.5 0 0 1 13 0M16 4.8a3.5 3.5 0 0 1 0 6.4M18.5 14.6a6.5 6.5 0 0 1 3 5.4" /></>,
  audit: <><path d="M6 3h9l4 4v14H6zM15 3v4h4M9.5 12h6M9.5 16h6" /></>,
  diagnostics: <path d="M2.5 12H7l3-7.5 4.5 15 3-7.5h4" />,
  sun: <><circle cx="12" cy="12" r="4" /><path d="M12 2.5v2M12 19.5v2M2.5 12h2M19.5 12h2M5.3 5.3l1.4 1.4M17.3 17.3l1.4 1.4M5.3 18.7l1.4-1.4M17.3 6.7l1.4-1.4" /></>,
  moon: <path d="M20 14.5A8.5 8.5 0 0 1 9.5 4a8.5 8.5 0 1 0 10.5 10.5z" />,
  refresh: <path d="M20 11a8 8 0 0 0-14.5-3.5L3.5 10M3.5 4.5V10H9M4 13a8 8 0 0 0 14.5 3.5l2-2.5M20.5 19.5V14H15" />,
  more: <path d="M5 12h.01M12 12h.01M19 12h.01" />,
  plus: <path d="M12 5v14M5 12h14" />,
  arrow: <path d="M4 12h16M14 6l6 6-6 6" />,
  swap: <path d="M4 8h15M15 4l4 4-4 4M20 16H5M9 12l-4 4 4 4" />,
  check: <path d="M5 12.5l4.5 4.5L19 7.5" />,
  device: <><rect x="3" y="4" width="18" height="12" rx="2" /><path d="M8 20h8M12 16v4" /></>,
  empty: <path d="M4 13l2.5-8h11L20 13v6H4zM4 13h5a3 3 0 0 0 6 0h5" />,
};
export type IconName = keyof typeof icons;
export function Icon({ name }: { name: IconName }) {
  return <svg className={`icon icon-${name}`} viewBox="0 0 24 24" aria-hidden="true">{icons[name]}</svg>;
}
export function BrandMark() { return <span className="brand-mark" aria-hidden="true">DM</span>; }

/* Confirmation dialog. Resolves true only when the person picks the action. */

type Confirmation = { title: string; message: React.ReactNode; action: string; danger?: boolean };
const ConfirmContext = createContext<(request: Confirmation) => Promise<boolean>>(async () => false);
export const useConfirm = () => useContext(ConfirmContext);

export function ConfirmProvider({ children }: { children: React.ReactNode }) {
  const [request, setRequest] = useState<Confirmation | null>(null);
  const settle = useRef<((confirmed: boolean) => void) | null>(null);
  const dialog = useRef<HTMLDialogElement>(null);
  const id = useId();
  const confirm = useCallback((next: Confirmation) => new Promise<boolean>(resolve => {
    settle.current?.(false);
    settle.current = resolve;
    setRequest(next);
  }), []);
  useEffect(() => { if (request && !dialog.current?.open) dialog.current?.showModal(); }, [request]);
  function answer(confirmed: boolean) {
    // Closing first returns focus to the control that asked.
    dialog.current?.close();
    setRequest(null);
    settle.current?.(confirmed);
    settle.current = null;
  }
  return <ConfirmContext.Provider value={confirm}>
    {children}
    <dialog ref={dialog} className="confirmation-dialog" aria-labelledby={`${id}-title`} aria-describedby={`${id}-message`}
      onCancel={event => { event.preventDefault(); answer(false); }}>
      {request && <>
        <h2 id={`${id}-title`}>{request.title}</h2>
        <p id={`${id}-message`}>{request.message}</p>
        <div className="confirmation-actions">
          <button className="button button-secondary" type="button" autoFocus onClick={() => answer(false)}>Cancel</button>
          <button className={`button button-${request.danger ? 'danger' : 'primary'}`} type="button" onClick={() => answer(true)}>{request.action}</button>
        </div>
      </>}
    </dialog>
  </ConfirmContext.Provider>;
}

/** A small menu for less common row actions. It opens above the table, so the table cannot clip it. */
export function RowMenu({ label, children }: { label: string; children: React.ReactNode }) {
  const id = useId();
  const trigger = useRef<HTMLButtonElement>(null);
  const menu = useRef<HTMLDivElement>(null);
  const [open, setOpen] = useState(false);
  useEffect(() => {
    if (!open) return;
    const close = () => menu.current?.hidePopover();
    window.addEventListener('scroll', close, { passive: true });
    window.addEventListener('resize', close);
    return () => {
      window.removeEventListener('scroll', close);
      window.removeEventListener('resize', close);
    };
  }, [open]);
  function place(event: React.ToggleEvent<HTMLDivElement>) {
    if (event.newState !== 'open' || !trigger.current) return;
    const box = trigger.current.getBoundingClientRect();
    const below = box.bottom < window.innerHeight / 2;
    event.currentTarget.style.top = below ? `${box.bottom + 4}px` : 'auto';
    event.currentTarget.style.bottom = below ? 'auto' : `${window.innerHeight - box.top + 4}px`;
    event.currentTarget.style.right = `${document.documentElement.clientWidth - box.right}px`;
  }
  return <>
    <button ref={trigger} type="button" className="icon-button" aria-label={label} title={label} aria-expanded={open} popoverTarget={id}><Icon name="more" /></button>
    <div ref={menu} id={id} popover="auto" className="row-menu" onBeforeToggle={place}
      onToggle={event => setOpen(event.newState === 'open')} onClick={() => menu.current?.hidePopover()}>{children}</div>
  </>;
}

/** Moves to a panel that opened elsewhere on the page. */
const systemDark = window.matchMedia('(prefers-color-scheme: dark)');
function watchSystemColor(changed: () => void) {
  systemDark.addEventListener('change', changed);
  return () => systemDark.removeEventListener('change', changed);
}
/** The theme on screen. Without a chosen theme, it is the computer's own setting. */
export function useShownTheme(preference: 'light' | 'dark' | 'system'): 'light' | 'dark' {
  const dark = useSyncExternalStore(watchSystemColor, () => systemDark.matches);
  return preference === 'system' ? (dark ? 'dark' : 'light') : preference;
}

export function focusHeading(heading: HTMLElement | null) {
  heading?.focus({ preventScroll: true });
  heading?.scrollIntoView({ block: 'start' });
}
