import React, { createContext, useContext, useEffect, useMemo, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { createBrowserRouter, Link, Navigate, Outlet, Route, RouterProvider, Routes, useBlocker, useLocation, useOutletContext, useSearchParams } from 'react-router-dom';
import { api, apiBasePath, ApiError, del, onSessionEnded, patch, post, preauthPost, put, setApiSession, type SessionBootstrap } from './api';
import { RunPublicationDetails, RunSchemaDetails } from './runEvidence';
import {
  accountEventLabel, appMount, BrandMark, browserName, ConfirmProvider, countLabel, durationLabel, focusHeading,
  formatTime, Icon, providerName, RowMenu, sentence, statusLabel, StatusPill, statusTone, Time, useConfirm, usePageTitle,
  type IconName, useShownTheme,
} from './ui';
import './style.css';

type SessionState = { value: SessionBootstrap | null; loading: boolean; ended: boolean; endSession: () => Promise<void>; refresh: () => Promise<SessionBootstrap> };
const SessionContext = createContext<SessionState>({ value: null, loading: true, ended: false, endSession: async () => {}, refresh: async () => { throw new Error('Session context unavailable'); } });
const useSession = () => useContext(SessionContext);

function App() {
  const [value, setValue] = useState<SessionBootstrap | null>(null);
  const [loading, setLoading] = useState(true);
  // useBlocker needs a data router. The routes themselves stay in AppRoutes.
  const [sessionEnded, setSessionEnded] = useState(false);
  const [router] = useState(() => createBrowserRouter(
    [{ path: '*', element: <AppRoutes /> }], { basename: appMount || undefined },
  ));
  const refresh = async () => {
    const session = await api<SessionBootstrap>('/session');
    if (session.user?.preferred_color_mode === 'system') delete document.documentElement.dataset.theme;
    else if (session.user) document.documentElement.dataset.theme = session.user.preferred_color_mode;
    setApiSession(session);
    setValue(session);
    setLoading(false);
    if (session.authenticated) setSessionEnded(false);
    return session;
  };
  // Clearing the session lets RequireAuth open sign-in and come back to this page afterwards.
  const endSession = async () => {
    setSessionEnded(true);
    await refresh();
  };
  useEffect(() => { void refresh().catch(() => setLoading(false)); }, []);
  const context = useMemo(() => ({ value, loading, ended: sessionEnded, endSession, refresh }), [value, loading, sessionEnded]);
  return <SessionContext.Provider value={context}>
    {loading ? <div className="boot-screen"><span className="spinner" />Loading Data Mover</div> : <ConfirmProvider><RouterProvider router={router} /></ConfirmProvider>}
  </SessionContext.Provider>;
}

function AppRoutes() {
  const session = useSession();
  return <Routes>
    <Route path="/" element={<Navigate replace to={session.value?.authenticated ? '/pipeline' : '/login'} />} />
    <Route path="/login" element={<LoginPage />} />
    <Route path="/register" element={<RegisterPage />} />
    <Route path="/password/forgot" element={<ForgotPage />} />
    <Route path="/password/reset" element={<ResetPage />} />
    <Route path="/registration/verify" element={<VerifyPage />} />
    <Route path="/invitations/accept" element={<InviteAcceptPage />} />
    <Route element={<RequireAuth />}>
      <Route element={<AppShell />}>
        <Route path="/pipeline" element={<PipelinePage />} />
        <Route path="/profile" element={<ProfilePage />} />
        <Route path="/security" element={<ConnectionsPage />} />
        <Route element={<RequireAdmin />}>
          <Route path="/admin/users" element={<AdminUsersPage />} />
          <Route path="/admin/audit" element={<AuditPage />} />
          <Route path="/admin/diagnostics" element={<DiagnosticsPage />} />
        </Route>
      </Route>
    </Route>
    <Route path="*" element={<NotFound />} />
  </Routes>;
}

function RequireAuth() {
  const session = useSession();
  const location = useLocation();
  if (!session.value?.authenticated) return <Navigate to={`/login?next=${encodeURIComponent(location.pathname + location.search)}`} replace />;
  return <Outlet />;
}

function RequireAdmin() {
  const { value } = useSession();
  if (value?.user?.roles.includes('administrator')) return <Outlet />;
  return <>
    <PageTitle title="Administrator access required" />
    <Link to="/pipeline">Return to pipelines</Link>
  </>;
}

function Notice({ children, tone = 'info' }: { children: React.ReactNode; tone?: 'info' | 'success' | 'danger' }) {
  return <div className={`notice notice-${tone}`} role={tone === 'danger' ? 'alert' : 'status'}>{children}</div>;
}
function ErrorText({ error }: { error: unknown }) {
  if (!error) return null;
  const e = error instanceof ApiError ? error : new ApiError('Something went wrong.', 500);
  return <Notice tone="danger">{e.message}{e.reference ? <span className="reference">Reference: {e.reference}</span> : null}</Notice>;
}
function PageTitle({ eyebrow, title, description, actions }: { eyebrow?: string; title: string; description?: string; actions?: React.ReactNode }) {
  usePageTitle(title);
  return <header className="page-heading"><div>{eyebrow && <div className="eyebrow">{eyebrow}</div>}<h1>{title}</h1>{description && <p>{description}</p>}</div>{actions && <div className="page-actions">{actions}</div>}</header>;
}
function Spinner() { return <span className="spinner" aria-label="Loading" />; }
function Empty({ title, detail }: { title: string; detail: string }) { return <div className="empty-state"><span className="empty-mark"><Icon name="empty" /></span><h3>{title}</h3><p>{detail}</p></div>; }
function LoadingState() { return <div className="loading-state"><Spinner /> Loading…</div>; }
function Field({ label, hint, children }: { label: string; hint?: string; children: React.ReactNode }) { return <label className="field"><span className="field-label">{label}</span>{children}{hint && <small>{hint}</small>}</label>; }
function TextInput(props: React.ComponentPropsWithRef<'input'>) { return <input className="input" {...props} />; }
function SelectInput(props: React.SelectHTMLAttributes<HTMLSelectElement>) { return <select className="input" {...props} />; }
function Button({ kind = 'primary', ...props }: React.ButtonHTMLAttributes<HTMLButtonElement> & { kind?: 'primary' | 'secondary' | 'ghost' | 'danger' }) { return <button className={`button button-${kind}`} {...props} />; }
function PasswordRule() { return <small id="password-rule" className="muted">Use at least 15 characters.</small>; }
function safeLoginTarget(value: string): string {
  const path = value.split(/[?#]/, 1)[0];
  const safe = value.startsWith('/') && !value.startsWith('//') &&
    !value.includes('\\') && !/[\u0000-\u001f]/.test(value) &&
    path.replace(/\/$/, '') !== '/login';
  return safe ? value : '/pipeline';
}

function LoginPage() {
  const session = useSession();
  const [params] = useSearchParams();
  const acceptedNext = useRef<string | null>(null);
  const [showPassword, setShowPassword] = useState(false);
  const [email, setEmail] = useState(''); const [password, setPassword] = useState(''); const [busy, setBusy] = useState(false); const [error, setError] = useState<unknown>(null);
  const next = safeLoginTarget(params.get('next') || '/pipeline');
  if (session.value?.authenticated) return <Navigate to={acceptedNext.current || next} replace />;
  async function submit(event: React.FormEvent) {
    event.preventDefault(); setBusy(true); setError(null);
    try {
      const result = await preauthPost<{ next: string }>('/auth/login', { email, password, next });
      acceptedNext.current = safeLoginTarget(result.next);
      await session.refresh();
    } catch (e) { setError(e); } finally { setBusy(false); }
  }
  async function federated() {
    setBusy(true); setError(null);
    try {
      const result = await preauthPost<{ next: string }>('/auth/federated', { next });
      acceptedNext.current = safeLoginTarget(result.next);
      await session.refresh();
    }
    catch (e) { setError(e); } finally { setBusy(false); }
  }
  return <AuthFrame title="Welcome back" subtitle="Sign in to continue to your data workspace">
    {session.ended && <Notice>Your session ended. Sign in to go back to where you were.</Notice>}
    {session.value?.features.demo && <Notice>Demo mode uses simulated provider data and does not contact remote systems.</Notice>}
    <ErrorText error={error} />
    {session.value?.authentication_mode === 'trusted_header' ? <div className="form-stack"><p className="muted">Sign in with your organization’s trusted identity.</p><Button disabled={busy} onClick={() => void federated()}>{busy ? 'Verifying…' : 'Continue with organization sign-in'}</Button><Link to="/register">Request an account</Link></div> : <form className="form-stack" onSubmit={submit}>
      <Field label="Email address"><TextInput autoComplete="username" type="email" required value={email} onChange={e => setEmail(e.target.value)} /></Field>
      <div className="field"><label className="field-label" htmlFor="login-password">Password</label><div className="password-input-row"><TextInput id="login-password" autoComplete="current-password" type={showPassword ? 'text' : 'password'} required value={password} onChange={e => setPassword(e.target.value)} /><button className="button button-secondary password-visibility" type="button" aria-controls="login-password" aria-pressed={showPassword} onClick={() => setShowPassword(value => !value)}>{showPassword ? 'Hide password' : 'Show password'}</button></div></div>
      <Button disabled={busy}>{busy ? 'Signing in…' : 'Sign in'} <Icon name="arrow" /></Button>
      <div className="form-links"><Link to="/password/forgot">Forgot password?</Link>{session.value?.features.registration && <Link to="/register">Request an account</Link>}</div>
    </form>}
    <div className="auth-foot"><span className="secure-dot" /> Protected by your organization’s sign-in policy</div>
  </AuthFrame>;
}
function AuthFrame({ title, subtitle, children }: { title: string; subtitle: string; children: React.ReactNode }) {
  usePageTitle(title);
  return <main className="auth-layout"><div className="auth-brand"><BrandMark /><span>DATA MOVER</span></div><section className="auth-card"><div className="auth-kicker">SECURE DATA TRANSFER</div><h1>{title}</h1><p className="muted">{subtitle}</p>{children}</section><div className="auth-footer">Encrypted connections · Auditable runs · Owner-scoped access</div></main>;
}
function RegisterPage() {
  const session = useSession(); const [email, setEmail] = useState(''); const [fullName, setFullName] = useState(''); const [done, setDone] = useState(false); const [error, setError] = useState<unknown>(null); const [busy, setBusy] = useState(false);
  async function submit(event: React.FormEvent) { event.preventDefault(); setBusy(true); setError(null); try { await preauthPost('/auth/register', { email, full_name: fullName }); setDone(true); } catch (e) { setError(e); } finally { setBusy(false); } }
  if (!session.value?.features.registration) return <Navigate to="/login" replace />;
  return <AuthFrame title={done ? 'Check your inbox' : 'Request an account'} subtitle={done ? 'If the address is eligible, we sent verification instructions.' : 'Use your approved organization email to request access.'}>
    {done ? <><Notice tone="success">Your request has been received. Follow the verification link in your email.</Notice><Link to="/login" className="button button-secondary">Back to sign in</Link></> : <><ErrorText error={error} /><form className="form-stack" onSubmit={submit}><Field label="Full name"><TextInput autoComplete="name" value={fullName} onChange={e => setFullName(e.target.value)} /></Field><Field label="Organization email"><TextInput type="email" required value={email} onChange={e => setEmail(e.target.value)} /></Field><Button disabled={busy}>{busy ? 'Submitting…' : 'Request access'}</Button></form><div className="form-links"><Link to="/login">Back to sign in</Link></div></>}
  </AuthFrame>;
}
function ForgotPage() {
  const [email, setEmail] = useState(''); const [done, setDone] = useState(false); const [error, setError] = useState<unknown>(null); const [busy, setBusy] = useState(false);
  async function submit(event: React.FormEvent) { event.preventDefault(); setBusy(true); setError(null); try { await preauthPost('/auth/password/forgot', { email }); setDone(true); } catch (e) { setError(e); } finally { setBusy(false); } }
  return <AuthFrame title="Reset your password" subtitle="We’ll send a secure reset link if your account is eligible.">{done ? <><Notice tone="success">If the account exists and can sign in with a password, a reset link was sent.</Notice><Link to="/login" className="button button-secondary">Return to sign in</Link></> : <><ErrorText error={error} /><form className="form-stack" onSubmit={submit}><Field label="Email address"><TextInput type="email" required value={email} onChange={e => setEmail(e.target.value)} /></Field><Button disabled={busy}>{busy ? 'Sending…' : 'Send reset link'}</Button></form><div className="form-links"><Link to="/login">Back to sign in</Link></div></>}</AuthFrame>;
}
function IncompleteLink({ reset = false }: { reset?: boolean }) {
  return <AuthFrame title="This link is incomplete" subtitle="Open the full link from your email, including everything after the question mark.">
    <div className="form-stack">
      {reset ? <Link className="button button-primary" to="/password/forgot">Request a new reset link</Link>
        : <p className="muted">If you no longer have the original email, ask your administrator for a new link.</p>}
      <Link to="/login">Return to sign in</Link>
    </div>
  </AuthFrame>;
}

function ResetPage() {
  const [params] = useSearchParams();
  const token = params.get('token') || '';
  const [password, setPassword] = useState('');
  const [confirm, setConfirm] = useState('');
  const [showMismatch, setShowMismatch] = useState(false);
  const confirmInput = useRef<HTMLInputElement>(null);
  const [done, setDone] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);
  const mismatch = showMismatch && password !== confirm;

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    setError(null);
    if (password !== confirm) {
      setShowMismatch(true);
      confirmInput.current?.focus();
      return;
    }
    setShowMismatch(false);
    setBusy(true);
    try { await preauthPost('/auth/password/reset', { token, password, password_confirm: confirm }); setDone(true); }
    catch (e) { setError(e); } finally { setBusy(false); }
  }

  if (!token.trim()) return <IncompleteLink reset />;
  return <AuthFrame title="Choose a new password" subtitle="Reset links are single use and expire automatically.">
    {done ? <>
      <Notice tone="success">Password updated. Existing sessions were revoked.</Notice>
      <Link to="/login" className="button button-secondary">Sign in</Link>
    </> : <>
      <ErrorText error={error} />
      <form className="form-stack" onSubmit={submit}>
        <Field label="New password">
          <TextInput aria-describedby="password-rule" type="password" autoComplete="new-password" required value={password} onChange={e => setPassword(e.target.value)} />
        </Field>
        <PasswordRule />
        <Field label="Confirm password">
          <TextInput ref={confirmInput} type="password" autoComplete="new-password" required value={confirm}
            onChange={e => setConfirm(e.target.value)} aria-invalid={mismatch || undefined}
            aria-describedby={mismatch ? 'reset-password-mismatch' : undefined} />
        </Field>
        {mismatch && <p className="field-error" id="reset-password-mismatch" role="alert">Passwords do not match.</p>}
        <Button disabled={busy || !token}>{busy ? 'Updating…' : 'Update password'}</Button>
      </form>
    </>}
  </AuthFrame>;
}
function VerifyPage() {
  const session = useSession();
  const [params] = useSearchParams();
  const token = params.get('token') || '';
  const [password, setPassword] = useState('');
  const [confirm, setConfirm] = useState('');
  const [done, setDone] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);
  async function submit(event: React.FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await preauthPost('/auth/verify', { token, password, password_confirm: confirm });
      setDone(true);
    } catch (error) {
      setError(error);
    } finally {
      setBusy(false);
    }
  }
  if (!token.trim()) return <IncompleteLink />;
  return <AuthFrame title="Verify your email" subtitle="Confirm your address to finish your access request.">
    {done ? <>
      <Notice tone="success">Your email is verified. An administrator will review your request.</Notice>
      <Link to="/login" className="button button-secondary">Continue</Link>
    </> : <>
      <ErrorText error={error} />
      <form className="form-stack" onSubmit={submit}>
        {session.value?.features.local_password && <>
          <Field label="Choose a password"><TextInput aria-describedby="password-rule" type="password" autoComplete="new-password" required value={password} onChange={event => setPassword(event.target.value)} /></Field>
          <PasswordRule />
          <Field label="Confirm password"><TextInput type="password" autoComplete="new-password" required value={confirm} onChange={event => setConfirm(event.target.value)} /></Field>
        </>}
        <Button disabled={busy || !token}>{busy ? 'Verifying…' : 'Verify email'}</Button>
      </form>
    </>}
  </AuthFrame>;
}
function InviteAcceptPage() {
  const session = useSession(); const [params] = useSearchParams(); const token = params.get('token') || ''; const [fullName, setFullName] = useState(''); const [password, setPassword] = useState(''); const [confirm, setConfirm] = useState(''); const [done, setDone] = useState(false); const [error, setError] = useState<unknown>(null); const [busy, setBusy] = useState(false);
  async function submit(event: React.FormEvent) { event.preventDefault(); setBusy(true); setError(null); try { await preauthPost('/auth/invitations/accept', { token, full_name: fullName, password, password_confirm: confirm }); setDone(true); } catch (e) { setError(e); } finally { setBusy(false); } }
  if (!token.trim()) return <IncompleteLink />;
  return <AuthFrame title="Accept your invitation" subtitle="Complete your account setup to join Data Mover.">{done ? <><Notice tone="success">Invitation accepted. You can now sign in.</Notice><Link to="/login" className="button button-secondary">Go to sign in</Link></> : <><ErrorText error={error} /><form className="form-stack" onSubmit={submit}><Field label="Full name"><TextInput autoComplete="name" value={fullName} onChange={e => setFullName(e.target.value)} /></Field>{session.value?.features.local_password && <><Field label="Password"><TextInput aria-describedby="password-rule" type="password" autoComplete="new-password" required value={password} onChange={e => setPassword(e.target.value)} /></Field><PasswordRule /><Field label="Confirm password"><TextInput type="password" autoComplete="new-password" required value={confirm} onChange={e => setConfirm(e.target.value)} /></Field></>}<Button disabled={busy || !token}>{busy ? 'Accepting…' : 'Accept invitation'}</Button></form></>}</AuthFrame>;
}

function AppShell() {
  const { value, refresh, endSession } = useSession(); const confirm = useConfirm(); const draftDirty = useRef(false); const [keepDraft, setKeepDraft] = useState(false); const [logoutError, setLogoutError] = useState<unknown>(null);
  const mainContent = useRef<HTMLElement>(null);
  const user = value!.user!; const isAdmin = user.roles.includes('administrator');
  const theme = useShownTheme(user.preferred_color_mode);
  async function toggleTheme() {
    const color_mode = theme === 'dark' ? 'light' : 'dark';
    try { await put('/account/theme', { color_mode }); await refresh(); }
    catch (error) { setLogoutError(error); }
  }
  async function logout() {
    if (draftDirty.current && !await confirm(discardPipeline)) return;
    try { await post('/auth/logout', {}); await refresh(); }
    catch (error) { setLogoutError(error); }
  }
  // An unsaved pipeline stays on screen when the session ends, so the person can sign in elsewhere and still save it.
  useEffect(() => onSessionEnded(() => {
    if (draftDirty.current) setKeepDraft(true);
    else void endSession().catch(() => {});
  }), []);
  useEffect(() => {
    if (!keepDraft) return;
    const resume = () => {
      void api<SessionBootstrap>('/session').then(async session => {
        if (session.authenticated && session.user?.id === user.id) { await refresh(); setKeepDraft(false); }
      }).catch(() => {});
    };
    window.addEventListener('focus', resume);
    return () => window.removeEventListener('focus', resume);
  }, [keepDraft, user.id]);
  return <div className="app-frame">
    <a className="skip-link" href="#main-content" onClick={event => { event.preventDefault(); mainContent.current?.focus(); mainContent.current?.scrollIntoView({ block: 'start' }); }}>Skip to main content</a>
    <header className="topbar">
      <Link className="brand" to="/pipeline"><BrandMark /><span>Data Mover<small>Workspace</small></span></Link>
      <div className="topbar-right">
        <span className="environment-tag">{value?.features.demo ? 'DEMO' : 'SECURE WORKSPACE'}</span>
        <button className="icon-button" onClick={() => void toggleTheme()} aria-label="Toggle color theme"><Icon name={theme === 'dark' ? 'sun' : 'moon'} /></button>
        <div className="user-chip"><span className="avatar">{(user.full_name || user.email).slice(0, 1).toUpperCase()}</span><span className="user-name">{user.full_name || user.email}<small>{isAdmin ? 'Administrator' : 'Member'}</small></span></div>
        <Button kind="ghost" onClick={() => void logout()}>Sign out</Button>
      </div>
    </header>
    <div className="workspace">
      <aside className="sidebar">
        <div className="nav-label">WORKSPACE</div>
        <NavLink to="/pipeline" icon="pipelines" label="Pipelines" />
        <NavLink to="/security" icon="connections" label="Connections" />
        <NavLink to="/profile" icon="account" label="Account" />
        {isAdmin && <>
          <div className="nav-label nav-spaced">ADMINISTRATION</div>
          <NavLink to="/admin/users" icon="team" label="Team" />
          <NavLink to="/admin/audit" icon="audit" label="Audit log" />
          <NavLink to="/admin/diagnostics" icon="diagnostics" label="Diagnostics" />
        </>}
      </aside>
      <main id="main-content" className="main-content" tabIndex={-1} ref={mainContent}>
        {keepDraft && <Notice tone="danger">Your session ended, so this pipeline is not saved yet. <a href={`${appMount}/login`} target="_blank" rel="noreferrer">Sign in on a new tab</a>, then come back here and save.</Notice>}
        <ErrorText error={logoutError} /><Outlet context={draftDirty} />
      </main>
    </div>
  </div>;
}
function NavLink({ to, icon, label }: { to: string; icon: IconName; label: string }) {
  const location = useLocation(); const active = location.pathname === to || (to === '/pipeline' && location.pathname.startsWith('/pipeline'));
  return <Link className={`nav-link ${active ? 'active' : ''}`} to={to} aria-current={active ? 'page' : undefined}><span className="nav-icon"><Icon name={icon} /></span>{label}{active && <span className="nav-active" />}</Link>;
}

type RouteSide = 'source' | 'destination';

const emptySourceSelection = {
  source_object: '', source_locator: null, source_branch: '', source_upload_id: '',
  guardrail_source_key: '', column_type_overrides: {}, primary_key_columns: '',
};
const emptyDestinationKeys = {
  conflict_columns: '', primary_key_columns: '', auto_increment_primary_key: '',
};

const discardPipeline = { title: 'Discard your unsaved pipeline changes?', message: 'The changes you made in the pipeline form will be lost.', action: 'Discard changes', danger: true };

function providerReady(provider: any, side: RouteSide) {
  if (['not_required', 'connected'].includes(provider.connection_status)) return true;
  // An untested Foundry connection can still create its first dataset.
  return side === 'destination' && provider.dataset_creation && provider.connection_status === 'untested';
}

// Matches FoundryUploadLocator: the server renames or rejects any other existing file.
function canBeDestination(provider: string, object: string) {
  return !['mss', 'mcscop'].includes(provider)
    || (/^[A-Za-z0-9._-]{1,240}$/.test(object) && object.endsWith('.parquet') && !object.includes('..'));
}

function writeModesFor(provider: any, object: string): string[] {
  return (provider?.write_modes || []).filter((mode: string) => {
    if (provider.provider === 'databricks') return (mode === 'create') === (object === '__new__');
    if (provider.provider === 'postgres' && object === '__new__') return mode !== 'upsert';
    return true;
  });
}

// Reviewing a source refreshes its locator and key, which are not edits by themselves.
function editableDraft(draft: any, decisions: Record<string, string>) {
  const { source_locator: _source, destination_locator: _destination, guardrail_source_key: _key, ...fields } = draft;
  return JSON.stringify([fields, Object.entries(decisions).filter(([, action]) => action).sort()]);
}

const deletedHistory = 'deleted-pipelines';
const activeRunStatuses = ['queued', 'validating', 'extracting', 'loading', 'verifying'];
const lastRunFilters: Record<string, (status: string, active: boolean) => boolean> = {
  '': () => true,
  failed: status => statusTone(status) === 'danger',
  // An earlier transfer can still be active after a newer one ends.
  active: (_, active) => active,
  succeeded: status => status === 'succeeded',
  never: status => !status,
};

function PipelinePage() {
  const csvPicker = useRef<HTMLInputElement>(null);
  const [lastUpdate, setLastUpdate] = useState<Date | null>(null);
  const [stale, setStale] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const retryPoll = useRef<(() => void) | null>(null);
  const [providers, setProviders] = useState<any[]>([]);
  const [items, setItems] = useState<any[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [loading, setLoading] = useState(true);
  const [lastRunFilter, setLastRunFilter] = useState('');
  const [notice, setNotice] = useState('');
  const confirm = useConfirm();
  const starting = useRef(false);
  const listRequests = useRef({ sent: 0, shown: 0 });
  const focusTarget = useRef<Element | null>(null);
  const [focusReturns, setFocusReturns] = useState(0);
  const runHeading = useRef<HTMLHeadingElement>(null);
  const formHeading = useRef<HTMLHeadingElement>(null);
  const listHeading = useRef<HTMLHeadingElement>(null);
  const revealRun = useRef('');
  const opener = useRef<{ run: Element | null; form: Element | null }>({ run: null, form: null });
  const [formOpened, setFormOpened] = useState(0);
  const [savedName, setSavedName] = useState('');
  const [error, setError] = useState<unknown>(null);
  const [saveError, setSaveError] = useState<unknown>(null);
  const saveFeedback = useRef<HTMLDivElement>(null);
  const [savedForm, setSavedForm] = useState('');
  const [historySelection, setHistorySelection] = useState({ pipelineId: '', page: 1 });
  const [run, setRun] = useState<any | null>(null);
  const [formOpen, setFormOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [draft, setDraft] = useState<any>({
    name: '', source_provider: '', destination_provider: '', write_mode: 'append',
    source_namespace: '', source_object: '', destination_namespace: '', destination_object: '',
    source_branch: '', destination_branch: '', destination_table_new: '',
    conflict_columns: '', primary_key_columns: '', auto_increment_primary_key: '',
    upsert_action: 'ignore', column_type_overrides: {},
  });
  const [sourceNamespaces, setSourceNamespaces] = useState<any[]>([]);
  const [sourceObjects, setSourceObjects] = useState<any[]>([]);
  const [destinationNamespaces, setDestinationNamespaces] = useState<any[]>([]);
  const [destinationObjects, setDestinationObjects] = useState<any[]>([]);
  const [upload, setUpload] = useState<any | null>(null);
  const [sourceTask, setSourceTask] = useState<'uploading' | 'reviewing' | null>(null);
  const selectionVersion = useRef({ source: 0, destination: 0 });
  const namespaceRequest = useRef({ source: 0, destination: 0 });
  const [namespacesLoading, setNamespacesLoading] = useState({ source: false, destination: false });
  const [review, setReview] = useState<any | null>(null);
  const [decisions, setDecisions] = useState<Record<string, string>>({});
  const [savedActions, setSavedActions] = useState<GuardrailSelection[]>([]);
  const [destinationReview, setDestinationReview] = useState<any | null>(null);
  const [showDatasetCreate, setShowDatasetCreate] = useState(false);
  const [datasetParentRid, setDatasetParentRid] = useState('');
  const [datasetName, setDatasetName] = useState('');
  const [datasetNotice, setDatasetNotice] = useState('');
  const [historyResult, setHistoryResult] = useState<{
    pipelineId: string;
    page: number;
    data?: any;
    error?: unknown;
  } | null>(null);
  const [historyRefresh, setHistoryRefresh] = useState(0);
  const [runDetailsAttempt, setRunDetailsAttempt] = useState(0);
  const [searchParams, setSearchParams] = useSearchParams();
  const runSequence = useRef(0);
  const runSubmissionKeys = useRef<Record<string, string>>({});
  const retrySubmissionKeys = useRef<Record<string, string>>({});
  const sourceProviders = providers.filter(provider => provider.source);
  const destinationProviders = providers.filter(provider => provider.destination && provider.writer_enabled);
  const selectedDestination = destinationProviders.find(provider => provider.provider === draft.destination_provider);
  const modes = writeModesFor(selectedDestination, draft.destination_object);
  const queryRunId = searchParams.get('run_id') || '';
  const queryPipelineId = searchParams.get('pipeline_id') || '';
  const terminalRun = ['succeeded', 'failed', 'failed_needs_reconciliation', 'cancelled', 'blocked'].includes(run?.status || '');
  const selected = items.find(item => item.id === historySelection.pipelineId);
  const archived = historySelection.pipelineId === deletedHistory;
  const selectedId: string | undefined = archived ? deletedHistory : selected?.id;
  const historyPage = historySelection.page;
  const historyRunId = run && (archived ? !run.pipeline_id : run.pipeline_id === selectedId) ? run.id : undefined;
  const historyRunFinished = Boolean(historyRunId && terminalRun);
  const currentHistory = historyResult?.pipelineId === selectedId && historyResult?.page === historyPage ? historyResult : null;
  const history = currentHistory?.data;
  const publicationPending = Boolean(run?.publication?.recovery_pending);
  const reviewFindings = review?.findings || [];
  const actionableFindings = reviewFindings.filter((finding: any) => !finding.table_level);
  const reviewComplete = Boolean(review?.complete && !review?.blocked && actionableFindings.every((finding: any) =>
    guardrailDecision(finding, decisions),
  ));

  // A saved route keeps its reviewed source, so its name can change without another review.
  const renameOnly = Boolean(draft.id && !reviewComplete && draft.name.trim() !== savedName
    && editableDraft({ ...draft, name: savedName }, decisions) === savedForm);
  const unsaved = formOpen && (editableDraft(draft, decisions) !== savedForm || Boolean(datasetParentRid || datasetName));
  const draftDirty = useOutletContext<React.RefObject<boolean>>();
  useEffect(() => {
    draftDirty.current = unsaved;
    return () => { draftDirty.current = false; };
  }, [draftDirty, unsaved]);
  const blocker = useBlocker(({ currentLocation, nextLocation }) =>
    unsaved && currentLocation.pathname !== nextLocation.pathname);
  useEffect(() => {
    if (blocker.state !== 'blocked') return;
    void confirm(discardPipeline).then(discard => { if (discard) blocker.proceed(); else blocker.reset(); });
  }, [blocker]);
  useEffect(() => {
    if (!unsaved) return;
    const warn = (event: BeforeUnloadEvent) => event.preventDefault();
    window.addEventListener('beforeunload', warn);
    return () => window.removeEventListener('beforeunload', warn);
  }, [unsaved]);
  useEffect(() => { if (saveError) saveFeedback.current?.focus(); }, [saveError]);
  // Buttons can't take focus while busy, so wait until they can.
  useEffect(() => {
    if (busy || !focusReturns) return;
    const frame = requestAnimationFrame(() => {
      const target = focusTarget.current;
      setFocusReturns(0);
      if (document.activeElement && document.activeElement !== document.body) return;
      if (target instanceof HTMLElement && target.isConnected && target !== document.body) target.focus();
      else listHeading.current?.focus();
    });
    return () => cancelAnimationFrame(frame);
  }, [busy, focusReturns]);
  async function confirmDiscard() { return !unsaved || confirm(discardPipeline); }
  useEffect(() => { if (formOpened) focusHeading(formHeading.current); }, [formOpened]);
  useEffect(() => {
    if (!run || revealRun.current !== run.id) return;
    revealRun.current = '';
    focusHeading(runHeading.current);
  }, [run?.id]);

  async function load() {
    setLoading(true); setError(null);
    try {
      const [providersResult] = await Promise.all([api<{ items: any[] }>('/providers'), refreshPipelines()]);
      setProviders(providersResult.items);
      setLoaded(true);
    } catch (e) { setError(e); } finally { setLoading(false); }
  }
  async function refreshPipelines(): Promise<any[]> {
    const request = ++listRequests.current.sent;
    const result = await api<{ items: any[] }>('/pipelines');
    // A slow response must not replace the list from a request sent after it.
    if (request > listRequests.current.shown) {
      listRequests.current.shown = request;
      setItems(result.items);
    }
    return result.items;
  }
  useEffect(() => { void load(); }, []);
  // Keep the last result current while a transfer runs with its panel closed.
  const listActive = items.some(item => item.has_active_run);
  useEffect(() => {
    if (!listActive) return;
    const timer = window.setTimeout(() => void refreshPipelines().catch(() => setItems(current => [...current])), 5000);
    return () => window.clearTimeout(timer);
  }, [items, listActive]);
  useEffect(() => {
    if (loaded && historyRunFinished) void refreshPipelines().catch(() => {});
  }, [historyRunId, historyRunFinished]);

  useEffect(() => {
    // A transfer started here is already on screen before the address names it.
    if (run && run.id === queryRunId) return;
    setStale(false);
    setRefreshing(false);
    setLastUpdate(null);
    if (!queryRunId) { setRun(null); runSequence.current = 0; return; }
    let alive = true;
    setRun(null); runSequence.current = 0;
    void api<{ run: any }>(`/runs/${encodeURIComponent(queryRunId)}?latest=true&limit=8`)
      .then(result => {
        if (!alive) return;
        runSequence.current = maxSequence(result.run.events || []);
        setRun(result.run);
        setLastUpdate(new Date());
        if (result.run.pipeline_id) selectPipeline(result.run.pipeline_id);
      })
      .catch(e => { if (alive) setError(e); });
    return () => { alive = false; };
  }, [queryRunId, runDetailsAttempt]);

  useEffect(() => {
    if (!queryRunId && queryPipelineId) selectPipeline(queryPipelineId);
  }, [queryPipelineId, queryRunId]);

  useEffect(() => {
    if (!run || (terminalRun && !publicationPending)) return;
    const activeId = run.id;
    let alive = true;
    let timer = 0;
    const interval = terminalRun ? 5000 : 1800;
    let delay = interval;
    const poll = async () => {
      retryPoll.current = null;
      try {
        const result = await api<{ run: any }>(`/runs/${encodeURIComponent(activeId)}?latest=true&limit=8&after_sequence=${runSequence.current}`);
        if (!alive) return;
        const updates = result.run.events || [];
        runSequence.current = Math.max(runSequence.current, maxSequence(updates));
        setRun((current: any) => current?.id === activeId
          ? { ...result.run, events: mergeRunEvents(current.events || [], updates) }
          : current);
        setLastUpdate(new Date());
        setStale(false);
        setRefreshing(false);
        delay = interval;
      } catch {
        if (!alive) return;
        retryPoll.current = () => {
          window.clearTimeout(timer);
          void poll();
        };
        setStale(true);
        setRefreshing(false);
        delay = Math.min(Math.round(delay * 1.8), 15000);
      }
      if (alive) timer = window.setTimeout(() => void poll(), delay);
    };
    timer = window.setTimeout(() => void poll(), 1200);
    return () => { alive = false; retryPoll.current = null; window.clearTimeout(timer); };
  }, [run?.id, run?.status, terminalRun, publicationPending]);

  useEffect(() => {
    if (!selectedId) return;
    let current = true;
    const path = archived ? '/history/deleted-pipelines' : `/pipelines/${encodeURIComponent(selectedId)}/runs`;
    const url = `${path}?page=${historyPage}&limit=25`;
    void api<any>(url)
      .then(data => { if (current) setHistoryResult({ pipelineId: selectedId, page: historyPage, data }); })
      .catch(error => { if (current) setHistoryResult({ pipelineId: selectedId, page: historyPage, error }); });
    return () => { current = false; };
  }, [selectedId, archived, historyPage, historyRefresh, historyRunId, historyRunFinished]);

  function selectPipeline(id: string | null, resetPage = false) {
    const pipelineId = id || '';
    setHistorySelection(current => current.pipelineId === pipelineId && !resetPage
      ? current
      : { pipelineId, page: 1 });
  }
  function setHistoryPage(page: number) {
    setHistorySelection(current => ({ ...current, page }));
  }
  function setRunInUrl(id: string | null) {
    const params = new URLSearchParams(searchParams);
    if (id) params.set('run_id', id); else params.delete('run_id');
    setSearchParams(params, { replace: true });
  }
  function openRun(id: string) {
    opener.current.run = document.activeElement;
    if (run?.id === id && queryRunId === id) { focusHeading(runHeading.current); return; }
    revealRun.current = id;
    setError(null);
    if (queryRunId === id) {
      setRunDetailsAttempt(attempt => attempt + 1);
    } else {
      setRunInUrl(id);
    }
  }
  function closeRun() {
    setRun(null); runSequence.current = 0; setRunInUrl(null);
    void refreshPipelines().catch(() => {});
    returnFocus(opener.current.run);
  }
  function returnFocus(target: Element | null) {
    focusTarget.current = target;
    setFocusReturns(count => count + 1);
  }
  function showRun(value: any) {
    runSequence.current = maxSequence(value.events || []);
    setRun(value);
    setLastUpdate(new Date());
    setStale(false);
    setRefreshing(false);
    if (value.pipeline_id) selectPipeline(value.pipeline_id);
    setRunInUrl(value.id);
  }
  function invalidateSelection(side: RouteSide) {
    const version = ++selectionVersion.current[side];
    if (side === 'source') {
      setSourceTask(null);
      setReview(null);
      setDecisions({});
      setSavedActions([]);
    }
    setDestinationReview(null);
    return version;
  }
  function choose(side: RouteSide, provider: string) {
    invalidateSelection(side);
    void loadNamespaces(side, provider);
    if (side === 'source') {
      setSourceNamespaces([]);
      setSourceObjects([]);
      setUpload(null);
      setDraft((prev: any) => ({
        ...prev, ...emptySourceSelection, source_provider: provider, source_namespace: '',
      }));
    } else {
      setDestinationNamespaces([]);
      setDestinationObjects([]);
      setShowDatasetCreate(false);
      setDatasetNotice('');
      setDraft((prev: any) => ({
        ...prev, destination_provider: provider, destination_namespace: '', destination_object: '',
        destination_locator: null, destination_branch: '', destination_table_new: '',
        ...emptyDestinationKeys, write_mode: providers.find(item => item.provider === provider)?.write_modes?.[0] || 'append',
      }));
    }
  }
  function cancelNamespaces(side: RouteSide) {
    namespaceRequest.current[side] += 1;
    setNamespacesLoading(current => ({ ...current, [side]: false }));
  }
  async function loadNamespaces(side: RouteSide, provider = draft[`${side}_provider`]) {
    cancelNamespaces(side);
    if (!provider || provider === 'csv') return;
    const request = namespaceRequest.current[side];
    setNamespacesLoading(current => ({ ...current, [side]: true }));
    setError(null);
    try {
      const result = await api<{ items: any[] }>(`/catalog/${encodeURIComponent(provider)}/namespaces`);
      if (request !== namespaceRequest.current[side]) return;
      if (side === 'source') setSourceNamespaces(result.items); else setDestinationNamespaces(result.items);
    } catch (e) { if (request === namespaceRequest.current[side]) setError(e); }
    finally { if (request === namespaceRequest.current[side]) cancelNamespaces(side); }
  }
  async function loadObjects(side: RouteSide, namespace: string) {
    const provider = draft[`${side}_provider`];
    const version = invalidateSelection(side);
    if (side === 'source') {
      setSourceObjects([]);
      setDraft((prev: any) => ({ ...prev, ...emptySourceSelection, source_namespace: namespace }));
    } else {
      setDestinationObjects([]);
      setDraft((prev: any) => ({
        ...prev, destination_namespace: namespace, destination_object: '', destination_locator: null,
        destination_branch: '', destination_table_new: '', ...emptyDestinationKeys,
      }));
    }
    setError(null);
    if (!namespace) return;
    try {
      const result = await api<{ items: any[] }>(`/catalog/${encodeURIComponent(provider)}/objects?namespace=${encodeURIComponent(namespace)}`);
      if (version !== selectionVersion.current[side]) return;
      if (side === 'source') setSourceObjects(result.items); else setDestinationObjects(result.items);
    } catch (e) { if (version === selectionVersion.current[side]) setError(e); }
  }
  function setObject(side: RouteSide, object?: { name: string; locator?: any }) {
    invalidateSelection(side);
    const name = object?.name || '';
    const locator = object?.locator || null;
    if (side === 'source') {
      setDraft((prev: any) => ({
        ...prev, ...emptySourceSelection, source_object: name, source_locator: locator, source_branch: locator?.branch || '',
      }));
      return;
    }
    setDraft((prev: any) => {
      const creating = name === '__new__';
      let mode = prev.write_mode;
      if (prev.destination_provider === 'databricks') {
        if (creating) mode = 'create';
        else if (mode === 'create') mode = 'append';
      } else if (creating && mode === 'upsert') mode = 'append';
      return {
        ...prev, destination_object: name, destination_locator: locator, destination_table_new: '',
        destination_branch: creating ? prev.destination_branch : locator?.branch || '',
        ...emptyDestinationKeys, write_mode: mode,
      };
    });
  }
  function changeSourceBranch(branch: string) {
    invalidateSelection('source');
    setDraft((prev: any) => ({
      ...prev, source_branch: branch, source_locator: prev.source_locator ? { ...prev.source_locator, branch } : null,
      guardrail_source_key: '', column_type_overrides: {}, primary_key_columns: '',
    }));
  }
  async function onCsv(file: File | undefined) {
    if (!file) return;
    const version = invalidateSelection('source');
    setSourceTask('uploading'); setError(null); setUpload(null);
    setDraft((prev: any) => ({ ...prev, ...emptySourceSelection, source_namespace: '' }));
    try {
      const data = new FormData(); data.append('file', file);
      const result = await post<any>('/uploads/csv', data);
      if (version !== selectionVersion.current.source) return;
      setUpload(result);
      setDraft((prev: any) => ({ ...prev, source_namespace: 'uploaded', source_object: result.filename, source_upload_id: result.id, source_locator: result.locator }));
    } catch (e) { if (version === selectionVersion.current.source) setError(e); }
    finally { if (version === selectionVersion.current.source) setSourceTask(null); }
  }
  async function reviewSource() {
    const version = ++selectionVersion.current.source;
    setSourceTask('reviewing'); setError(null); setReview(null);
    try {
      const provider = draft.source_provider;
      let schema: any;
      let uploaded: any = null;
      let sourceKey = '';
      let locator = draft.source_locator;
      if (provider === 'csv') {
        uploaded = upload || (draft.source_upload_id ? await api<any>(`/uploads/csv/${encodeURIComponent(draft.source_upload_id)}`) : null);
        if (!uploaded) throw new Error('Upload a CSV file before reviewing the source.');
        locator = uploaded.locator;
        sourceKey = uploaded.guardrail_source_key;
        schema = { columns: uploaded.columns.map((column: any) => ({ name: column.name, data_type: column.inferred_type || 'unknown', nullable: column.nullable ?? true, sensitivity_markers: [] })), sensitivity_markers: [], column_sensitivity_markers: [], metadata_coverage: 'verified' };
      } else {
        if (!locator) throw new Error('Choose a source object before reviewing its schema.');
        schema = await post<any>(`/catalog/${encodeURIComponent(provider)}/inspect`, { locator });
        locator = schema.locator;
        sourceKey = schema.guardrail_source_key;
      }
      if (version !== selectionVersion.current.source) return;
      const metadataFindings: any[] = [];
      const metadataDetector = provider === 'databricks' ? 'databricks_metadata' : ['mss', 'mcscop'].includes(provider) ? 'foundry_metadata' : '';
      if (metadataDetector) {
        const markersByColumn = new Map<string, string[]>();
        for (const column of schema.columns || []) if (column.sensitivity_markers?.length) markersByColumn.set(column.name, column.sensitivity_markers);
        for (const item of schema.column_sensitivity_markers || []) if (item.markers?.length) markersByColumn.set(item.column, item.markers);
        for (const [column, markers] of markersByColumn) metadataFindings.push({ detector: metadataDetector, source: 'Provider metadata', column, count: null, markers });
      }
      const tableMarkers = schema.sensitivity_markers || [];
      const tableFinding = tableMarkers.length ? [{ detector: metadataDetector || 'provider_metadata', source: 'Provider metadata', column: 'Table-level sensitivity', count: null, markers: tableMarkers, table_level: true }] : [];
      const blockers: string[] = [];
      if (tableMarkers.length) blockers.push('A table-level sensitivity marking blocks this source. Resolve it in the provider first.');
      if (provider === 'databricks' && schema.metadata_coverage !== 'verified') blockers.push('Databricks sensitivity metadata coverage is incomplete. Verify access and review the source again.');
      const scanFindings = blockers.length ? [] : (await post<{ items: any[] }>(
        `/catalog/${encodeURIComponent(provider)}/scan`, { locator, source_upload_id: uploaded?.id || '' },
      )).items;
      if (version !== selectionVersion.current.source) return;

      const unique = new Map<string, any>();
      for (const finding of [...tableFinding, ...metadataFindings, ...scanFindings]) {
        const key = finding.table_level ? `table:${finding.detector}` : findingKey(finding);
        const previous = unique.get(key);
        unique.set(key, previous ? { ...previous, count: previous.count == null ? finding.count : finding.count == null ? previous.count : (BigInt(previous.count) + BigInt(finding.count)).toString(), markers: [...(previous.markers || []), ...(finding.markers || [])] } : finding);
      }
      const sourceChanged = draft.guardrail_source_key && draft.guardrail_source_key !== sourceKey;
      if (sourceChanged) setDecisions({});
      const columns = new Set(schema.columns.map((column: { name: string }) => column.name));
      for (const action of savedActions) {
        const key = findingKey(action);
        if ((!columns.size || columns.has(action.column)) && !unique.has(key)) {
          unique.set(key, { ...action, source: 'Saved decision', count: null, previouslySaved: true });
        }
      }
      if (uploaded && !upload) setUpload(uploaded);
      setDraft((prev: any) => ({ ...prev, source_locator: locator, guardrail_source_key: sourceKey }));
      setReview({ schema, findings: [...unique.values()], complete: blockers.length === 0, blocked: blockers.length > 0, blockers, sourceKey });
    } catch (e) { if (version === selectionVersion.current.source) setError(e); }
    finally { if (version === selectionVersion.current.source) setSourceTask(null); }
  }
  async function createFoundryDataset() {
    const version = invalidateSelection('destination');
    setBusy(true); setError(null); setDatasetNotice('');
    try {
      const created = await post<any>('/foundry/datasets', { provider: draft.destination_provider, parent_folder_rid: datasetParentRid, name: datasetName });
      // The first dataset also proves an untested connection works.
      void api<{ items: any[] }>('/providers').then(result => setProviders(result.items)).catch(() => {});
      if (version !== selectionVersion.current.destination) return;
      const namespace = { name: created.dataset_rid, display_name: created.name };
      cancelNamespaces('destination');
      setDestinationNamespaces(current => [namespace, ...current.filter(item => item.name !== created.dataset_rid)]);
      setDestinationObjects([]);
      setDraft((current: any) => ({ ...current, destination_namespace: created.dataset_rid, destination_object: '__new__', destination_table_new: '', destination_locator: null, destination_branch: created.branch || 'master', write_mode: 'replace' }));
      setDatasetNotice(`Created dataset ${created.name}. Choose a new output file name below.`);
      setShowDatasetCreate(false); setDatasetParentRid(''); setDatasetName('');
    } catch (e) { setError(e); }
    finally { setBusy(false); }
  }
  async function inspectDestination() {
    if (draft.destination_provider !== 'postgres' || !draft.destination_locator) return;
    const version = selectionVersion.current.destination;
    setBusy(true); setError(null); setDestinationReview(null);
    try {
      const schema = await post<any>('/catalog/postgres/inspect', { locator: draft.destination_locator });
      if (version !== selectionVersion.current.destination) return;
      const keys = [schema.primary_key || [], ...(schema.unique_constraints || [])].filter((key: string[]) => key.length);
      setDestinationReview({ keys, schema });
      if (keys.length && !keys.some((key: string[]) => key.join(',') === draft.conflict_columns)) setDraft((prev: any) => ({ ...prev, conflict_columns: keys[0].join(',') }));
    } catch (e) { if (version === selectionVersion.current.destination) setError(e); }
    finally { setBusy(false); }
  }
  async function save(event: React.FormEvent) {
    event.preventDefault();
    if (saveBlocker) return;
    setBusy(true); setError(null); setSaveError(null); setNotice('');
    try {
      if (renameOnly) {
        await patch(`/pipelines/${encodeURIComponent(draft.id)}`, { name: draft.name });
        await finishSave(draft.id);
        return;
      }
      const actions = actionableFindings.flatMap((finding: any) => {
        const action = guardrailDecision(finding, decisions);
        return action === 'hash' || action === 'remove' || action === 'keep'
          ? [{ detector: finding.detector, column: finding.column, action, review_key: action === 'keep' ? finding.review_key : '' }]
          : [];
      });
      const body = {
        ...draft, source_upload_id: upload?.id || draft.source_upload_id || '',
        guardrail_source_key: review?.sourceKey || draft.guardrail_source_key || '',
        guardrail_actions: actions,
        id: draft.id || '',
      };
      const result = await post<{ pipeline: any }>('/pipelines', body);
      await finishSave(result.pipeline.id);
    } catch (e) { setSaveError(e); } finally { setBusy(false); }
  }
  async function finishSave(id: string) {
    selectPipeline(id, true); setFormOpen(false); setLastRunFilter('');
    setNotice(`Saved “${draft.name.trim()}”.`);
    await load();
    focusHeading(listHeading.current);
  }
  async function hasActiveRun(pipelineId: string): Promise<boolean> {
    // Read the list again: a transfer may have started since it was loaded.
    // If another request went out meanwhile, this answer may be out of date, so read it once more.
    let latest: any[];
    let request: number;
    do {
      request = listRequests.current.sent + 1;
      latest = await refreshPipelines();
    } while (request !== listRequests.current.sent);
    return Boolean(latest.find(item => item.id === pipelineId)?.has_active_run);
  }
  /** Queues a transfer. Returns null when the person decides against running the pipeline twice at once. */
  async function submitRun(path: string, pipelineId: string, keys: Record<string, string>, keyId: string, action: string): Promise<any | null> {
    const name = items.find(item => item.id === pipelineId)?.name;
    const confirmSecond = () => confirm({
      title: name ? `“${name}” is already running` : 'This pipeline is already running',
      message: 'Running it again queues a second transfer, which can write the same rows twice.',
      action,
    });
    let allow_concurrent = false;
    if (await hasActiveRun(pipelineId)) {
      if (!await confirmSecond()) return null;
      allow_concurrent = true;
    }
    const idempotency_key = keys[keyId] || crypto.randomUUID().replaceAll('-', '');
    keys[keyId] = idempotency_key;
    const send = () => post<{ run: any }>(path, { idempotency_key, allow_concurrent });
    let result: { run: any };
    try { result = await send(); }
    catch (error) {
      // Another session started a transfer after the check above, and the server refused this one.
      if (!(error instanceof ApiError) || error.code !== 'run_active') throw error;
      void refreshPipelines().catch(() => {});
      if (!await confirmSecond()) return null;
      allow_concurrent = true;
      result = await send();
    }
    delete keys[keyId];
    return result.run;
  }
  async function start(pipeline: any) {
    if (starting.current) return;
    starting.current = true;
    opener.current.run = document.activeElement;
    setBusy(true); setError(null); setNotice('');
    try {
      const started = await submitRun(`/pipelines/${encodeURIComponent(pipeline.id)}/runs`, pipeline.id, runSubmissionKeys.current, pipeline.id, 'Run again');
      if (!started) { returnFocus(opener.current.run); return; }
      revealRun.current = started.id;
      selectPipeline(pipeline.id, true); showRun(started);
      void refreshPipelines().catch(() => {});
    } catch (e) { setError(e); } finally { starting.current = false; setBusy(false); }
  }
  async function cancel() {
    if (!run) return;
    try { const result = await post<{ run: any }>(`/runs/${encodeURIComponent(run.id)}/cancel`, {}); showRun({ ...result.run, events: mergeRunEvents(run.events || [], result.run.events || []) }); }
    catch (e) { setError(e); }
  }
  async function reconcile() {
    if (!run) return;
    try { const result = await post<{ run: any }>(`/runs/${encodeURIComponent(run.id)}/reconcile`, {}); showRun({ ...result.run, events: mergeRunEvents(run.events || [], result.run.events || []) }); }
    catch (e) { setError(e); }
  }
  async function releaseTarget() {
    if (!run) return;
    if (!await confirm({ title: 'Release this table lock?', message: 'Continue only if you checked the destination table and no Data Mover query is still running in Databricks. A later run could otherwise write the same rows twice.', action: 'Release table lock', danger: true })) return;
    try { const result = await post<{ run: any }>(`/runs/${encodeURIComponent(run.id)}/release-target`, {}); showRun({ ...result.run, events: mergeRunEvents(run.events || [], result.run.events || []) }); }
    catch (e) { setError(e); }
  }
  async function retry() {
    if (!run || starting.current) return;
    starting.current = true;
    const button = document.activeElement;
    setBusy(true); setError(null);
    try {
      const started = await submitRun(`/runs/${encodeURIComponent(run.id)}/retry`, run.pipeline_id, retrySubmissionKeys.current, run.id, 'Retry anyway');
      if (!started) { returnFocus(button); return; }
      revealRun.current = started.id; showRun(started);
      void refreshPipelines().catch(() => {});
    } catch (e) { setError(e); returnFocus(button); } finally { starting.current = false; setBusy(false); }
  }
  async function remove(item: any) {
    if (!await confirm({ title: `Delete “${item.name}”?`, message: 'You can still open its past transfers under Deleted pipeline runs.', action: 'Delete pipeline', danger: true })) return;
    setNotice('');
    try {
      await del(`/pipelines/${encodeURIComponent(item.id)}`);
      // A finished run is no longer polled, so clear its pipeline here.
      setRun((current: any) => current?.pipeline_id === item.id ? { ...current, pipeline_id: null } : current);
      if (historySelection.pipelineId === item.id) selectPipeline(deletedHistory, true);
      setHistoryRefresh(current => current + 1);
      await load();
    } catch (e) { setError(e); }
  }
  async function edit(item: any) {
    const button = document.activeElement;
    if (!await confirmDiscard()) return;
    opener.current.form = button;
    cancelNamespaces('source'); cancelNamespaces('destination'); setNotice('');
    if (csvPicker.current) csvPicker.current.value = '';
    const sourceVersion = invalidateSelection('source');
    const destinationVersion = invalidateSelection('destination');
    setBusy(true); setError(null); setSaveError(null); setUpload(null);
    setSourceNamespaces([]); setSourceObjects([]); setDestinationNamespaces([]); setDestinationObjects([]);
    resetDatasetSetup();
    const policy = item.write_policy || {};
    const newTarget = Boolean(item.destination_create);
    const locator = item.source_locator || {};
    const destinationLocator = item.destination_locator || {};
    const foundryTarget = ['mss', 'mcscop'].includes(item.destination_provider);
    const newTargetName = foundryTarget
      ? item.destination_object.replace(/\.snappy\.parquet$/, '')
      : item.destination_object;
    const actions: GuardrailSelection[] = item.guardrail_actions || [];
    const nextDraft = {
      id: item.id, name: item.name, source_provider: item.source_provider, source_namespace: item.source_namespace,
      source_object: item.source_object, source_locator: locator, source_upload_id: item.source_upload_id || '',
      source_branch: locator.branch || '', destination_provider: item.destination_provider,
      destination_namespace: item.destination_namespace, destination_object: newTarget ? '__new__' : item.destination_object,
      destination_table_new: newTarget ? newTargetName : '', destination_locator: destinationLocator,
      destination_branch: destinationLocator.branch || '', write_mode: item.write_mode,
      conflict_columns: (policy.conflict_columns || []).join(','), primary_key_columns: (policy.primary_key_columns || []).join(','),
      auto_increment_primary_key: policy.auto_increment_primary_key || '', upsert_action: policy.action || 'ignore',
      column_type_overrides: policy.column_type_overrides || {}, guardrail_source_key: actions.find(action => action.source_key)?.source_key || '',
    };
    setDraft(nextDraft); setSavedActions(actions);
    const savedDecisions = Object.fromEntries(actions.map(action => [findingKey(action), storedDecision(action.action, action.review_key)]));
    setDecisions(savedDecisions); setSavedForm(editableDraft(nextDraft, savedDecisions)); setSavedName(item.name);
    selectPipeline(item.id); setFormOpen(true); setFormOpened(count => count + 1); setDestinationReview(null);
    try {
      if (item.source_provider === 'csv' && item.source_upload_id) {
        const uploaded = await api<any>(`/uploads/csv/${encodeURIComponent(item.source_upload_id)}`);
        if (sourceVersion === selectionVersion.current.source) setUpload(uploaded);
      } else if (item.source_provider) {
        const [namespaces, objects] = await Promise.all([
          api<{ items: any[] }>(`/catalog/${encodeURIComponent(item.source_provider)}/namespaces`),
          api<{ items: any[] }>(`/catalog/${encodeURIComponent(item.source_provider)}/objects?namespace=${encodeURIComponent(item.source_namespace)}`),
        ]);
        if (sourceVersion === selectionVersion.current.source) {
          setSourceNamespaces(namespaces.items); setSourceObjects(objects.items);
        }
      }
      if (item.destination_provider && destinationVersion === selectionVersion.current.destination) {
        const [namespaces, objects] = await Promise.all([
          api<{ items: any[] }>(`/catalog/${encodeURIComponent(item.destination_provider)}/namespaces`),
          api<{ items: any[] }>(`/catalog/${encodeURIComponent(item.destination_provider)}/objects?namespace=${encodeURIComponent(item.destination_namespace)}`),
        ]);
        if (destinationVersion === selectionVersion.current.destination) {
          setDestinationNamespaces(namespaces.items); setDestinationObjects(objects.items);
        }
      }
    } catch (e) {
      if (sourceVersion === selectionVersion.current.source && destinationVersion === selectionVersion.current.destination) setError(e);
    } finally { setBusy(false); }
  }
  function resetDatasetSetup() {
    setShowDatasetCreate(false); setDatasetNotice(''); setDatasetParentRid(''); setDatasetName('');
  }
  async function closeDesigner() {
    if (!await confirmDiscard()) return;
    invalidateSelection('source');
    invalidateSelection('destination');
    setFormOpen(false);
    returnFocus(opener.current.form);
  }
  async function newPipeline() {
    const button = document.activeElement;
    if (!await confirmDiscard()) return;
    opener.current.form = button;
    invalidateSelection('source');
    invalidateSelection('destination');
    cancelNamespaces('source'); cancelNamespaces('destination'); setNotice('');
    resetDatasetSetup(); setError(null); setSaveError(null);
    const nextDraft = { name: '', source_provider: '', destination_provider: '', write_mode: 'append', source_namespace: '', source_object: '', destination_namespace: '', destination_object: '', source_branch: '', destination_branch: '', destination_table_new: '', conflict_columns: '', primary_key_columns: '', auto_increment_primary_key: '', upsert_action: 'ignore', column_type_overrides: {} };
    setDraft(nextDraft); setSavedForm(editableDraft(nextDraft, {})); setSavedName('');
    setUpload(null); selectPipeline(null); setFormOpen(true); setFormOpened(count => count + 1);
    setSourceNamespaces([]); setSourceObjects([]); setDestinationNamespaces([]); setDestinationObjects([]);
  }
  function swapRoute() {
    if (!canSwap) return;
    invalidateSelection('source');
    invalidateSelection('destination');
    // Saved locators can be stale or write-only, so take both ends from the loaded catalog.
    const source = destinationObjects.find(item => item.name === draft.destination_object);
    // A saved source may be gone, and the picker could not show it as the target.
    const target = sourceObjects.find(item => item.name === draft.source_object && canBeDestination(draft.source_provider, item.name));
    const nextModes = writeModesFor(swappedDestination, target?.name || '');
    const sourceBranch = source ? draft.destination_branch : '';
    const targetBranch = target ? draft.source_branch : '';
    setDraft((prev: any) => ({
      ...prev, ...emptySourceSelection, ...emptyDestinationKeys,
      write_mode: nextModes.includes(prev.write_mode) ? prev.write_mode : nextModes[0],
      source_provider: prev.destination_provider, source_namespace: prev.destination_namespace,
      source_object: source?.name || '', source_branch: sourceBranch,
      source_locator: source?.locator && sourceBranch ? { ...source.locator, branch: sourceBranch } : source?.locator || null,
      destination_provider: prev.source_provider, destination_namespace: prev.source_namespace,
      destination_object: target?.name || '', destination_branch: targetBranch, destination_table_new: '',
      destination_locator: target?.locator && targetBranch ? { ...target.locator, branch: targetBranch } : target?.locator || null,
    }));
    setSourceNamespaces(destinationNamespaces); setSourceObjects(destinationObjects); setDestinationNamespaces(sourceNamespaces); setDestinationObjects(sourceObjects);
    cancelNamespaces('source'); cancelNamespaces('destination');
    if (!destinationNamespaces.length) void loadNamespaces('source', draft.destination_provider);
    if (!sourceNamespaces.length) void loadNamespaces('destination', draft.source_provider);
  }

  const swappedDestination = destinationProviders.find(provider => provider.provider === draft.source_provider);
  const swappedSource = sourceProviders.find(provider => provider.provider === draft.destination_provider);
  const canSwap = Boolean(!busy && draft.destination_object !== '__new__'
    && swappedDestination && providerReady(swappedDestination, 'destination')
    && swappedSource && providerReady(swappedSource, 'source'));
  const selectedModes = modes.length ? modes : selectedDestination?.write_modes || [];
  const canCreate = draft.destination_provider === 'postgres' || Boolean(selectedDestination?.dataset_creation) || (draft.destination_provider === 'databricks' && Boolean(draft.destination_namespace));
  const destinationObjectOptions = destinationObjects.filter(item => canBeDestination(draft.destination_provider, item.name));
  const destinationKeys = destinationReview?.keys || [];
  const saveBlocker = nextStep();
  // The first thing still missing, in the order of the form.
  function nextStep() {
    if (sourceTask) return sourceTask === 'uploading' ? 'Uploading the file…' : 'Reviewing the source…';
    if (!draft.name.trim()) return 'Give the pipeline a name.';
    if (renameOnly) return '';
    if (!draft.source_provider) return 'Choose a source.';
    if (!draft.source_object) return draft.source_provider === 'csv' ? 'Choose a CSV file.' : 'Choose what to copy from the source.';
    if (!draft.destination_provider) return 'Choose a destination.';
    if (!draft.destination_namespace || !draft.destination_object) return 'Choose where the data goes.';
    if (draft.destination_object === '__new__' && !draft.destination_table_new) return 'Name the new destination.';
    if (draft.id && !unsaved && !review) return 'No changes to save yet.';
    if (review?.blocked) return 'This source can’t be used until the problem in its review is fixed.';
    if (!review) return `Review the source schema before you save.${draft.id ? ' A new name can be saved on its own.' : ''}`;
    if (!reviewComplete) return 'Choose an action for every sensitive-data finding.';
    if (draft.destination_provider === 'postgres' && draft.write_mode === 'upsert' && (!destinationReview || !draft.conflict_columns)) return 'Review the destination keys and choose one for the upsert.';
    return '';
  }
  const runPipelineName = items.find(item => item.id === run?.pipeline_id)?.name;
  // The open transfer is polled more often than the list, so it can hold the newer result.
  const lastRun = (item: any) => run?.pipeline_id === item.id && (!item.last_run || item.last_run.id === run.id) ? run : item.last_run;
  const listedItems = items.filter(item => lastRunFilters[lastRunFilter](lastRun(item)?.status || '', item.has_active_run));
  return <>
    <PageTitle eyebrow="DATA OPERATIONS" title="Pipelines" description="Configure routes, review their data policies, and monitor durable transfers." actions={<div className="page-actions"><Link className="button button-secondary" to="/security">Manage connections</Link><Button disabled={busy} onClick={() => void newPipeline()}><Icon name="plus" /> New pipeline</Button></div>} />
    <ErrorText error={error} />
    {notice && <Notice tone="success">{notice}</Notice>}
    {run && <section className={`panel run-panel run-${statusTone(run.status)}`}>
      <div className="panel-heading">
        <div>
          <div className="eyebrow">{terminalRun ? 'TRANSFER RESULT' : 'LIVE TRANSFER'}</div>
          <h2 ref={runHeading} tabIndex={-1} className="panel-focus-heading">{runHeadings[run.status] || sentence(run.status)}</h2>
          {runPipelineName && <small>{runPipelineName}</small>}
        </div>
        <Button kind="ghost" onClick={closeRun}>Close</Button>
      </div>
      {stale && <Notice tone="danger">
        Live updates interrupted. Status and destination impact may have changed.
        {lastUpdate && <> Last updated {lastUpdate.toLocaleTimeString()}.</>}
        {' '}<Button kind="secondary" disabled={refreshing} onClick={() => { setRefreshing(true); retryPoll.current?.(); }}>{refreshing ? 'Refreshing…' : 'Refresh transfer'}</Button>
      </Notice>}
      {run.error_summary && <Notice tone={statusTone(run.status) === 'danger' ? 'danger' : 'info'}>{run.error_summary}</Notice>}
      {terminalRun && !stale && <p className="run-outcome">{runOutcome(run)}</p>}
      {run.reconciliation_required && <Notice tone="danger">Destination state needs review. Inspect the target before recording reconciliation.</Notice>}
      <div className="run-actions">{!terminalRun && <Button kind="secondary" onClick={() => void cancel()}>Request cancellation</Button>}{run.reconciliation_required && !run.reconciliation_reviewed_at && <Button kind="secondary" onClick={() => void reconcile()}>I reviewed destination state</Button>}{terminalRun && run.publication?.releasable && (!run.reconciliation_required || run.reconciliation_reviewed_at) && <Button kind="secondary" onClick={() => void releaseTarget()}>Release table lock</Button>}{run.retryable && run.pipeline_id && <Button disabled={busy || run.publication?.target_protected} onClick={() => void retry()}>Retry with new run</Button>}</div>
      {run.retryable && !run.pipeline_id && <p className="muted">This transfer can’t be retried because its pipeline was deleted.</p>}
      <dl className="run-endpoints" aria-label="Transfer endpoints">
        <div>
          <dt>Source</dt>
          <dd>{run.source_endpoint?.provider || 'Source details unavailable'}</dd>
          {run.source_endpoint && <dd className="run-object-label">{run.source_endpoint.object_label}</dd>}
        </div>
        <div>
          <dt>Destination</dt>
          <dd>{run.destination_endpoint?.provider || 'Destination details unavailable'}</dd>
          {run.destination_endpoint && <dd className="run-object-label">{run.destination_endpoint.object_label}</dd>}
        </div>
      </dl>
      {(!terminalRun || run.status === 'succeeded') && <TransferStages status={run.status} />}
      <div className="run-metrics">
        <Metric label="Source rows" value={run.source_rows_measured ? wholeNumber(run.source_rows) : terminalRun ? 'Not measured' : 'Awaiting measurement'} />
        <Metric label="Loaded rows" value={run.data_impact === 'rolled_back' ? '0 rows kept' : run.loaded_rows_measured ? wholeNumber(run.loaded_rows) : terminalRun ? 'Not measured' : 'Awaiting measurement'} />
        <Metric label="Destination" value={stale ? 'Update unavailable' : impactLabels[run.data_impact] || 'No change recorded'} />
        <Metric label="Verification" value={verificationLabel(run.status, run.verification?.verification_level, terminalRun)} />
      </div>
      {run.events?.length > 0 && <ol className="event-list" aria-label="Transfer events">{run.events.slice(-8).map((event: any) => <li className="event-row" key={event.sequence}><span className={`event-dot event-${event.level}`} /><span>{event.level === 'error' && <b>Error: </b>}{event.message}</span><time dateTime={event.occurred_at}>{new Date(event.occurred_at).toLocaleTimeString()}</time></li>)}</ol>}
      {run.publication && <RunPublicationDetails publication={run.publication} />}
      {(terminalRun || run.schema_evidence) && <RunSchemaDetails evidence={run.schema_evidence ?? null} />}
      {run.guardrail?.findings?.length > 0 && <section className="run-evidence"><h3>Sensitive-data decisions</h3>{run.guardrail.findings.map((finding: any, index: number) => <div className="finding-row" key={`${finding.detector}-${finding.column}-${index}`}><b>{finding.column}</b><span>{finding.source || finding.detector}</span><span>{finding.action ? `${sentence(finding.action)} · ${finding.outcome || 'selected'}` : sentence(finding.outcome || 'review_required')}</span></div>)}</section>}
      <details className="run-evidence run-schema-details"><summary>Timing and run ID</summary>
        <dl className="run-timing">
          <div><dt>Queued</dt><dd>{run.queued_at ? <Time value={run.queued_at} /> : '—'}</dd></div>
          <div><dt>Started</dt><dd>{run.started_at ? <Time value={run.started_at} /> : '—'}</dd></div>
          <div><dt>Finished</dt><dd>{run.finished_at ? <Time value={run.finished_at} /> : '—'}</dd></div>
          <div><dt>Stage</dt><dd>{run.stage ? sentence(run.stage) : '—'}</dd></div>
          <div><dt>Attempt</dt><dd>{run.attempt || 1}</dd></div>
          <div><dt>Run ID</dt><dd className="mono">{run.id}</dd></div>
        </dl>
      </details>
    </section>}

    {formOpen && <section className="panel">
      <div className="panel-heading"><div><div className="eyebrow">ROUTE DESIGNER</div><h2 ref={formHeading} tabIndex={-1} className="panel-focus-heading">{draft.id ? 'Edit pipeline' : 'New pipeline'}</h2></div><Button kind="ghost" onClick={() => void closeDesigner()}>Close</Button></div>
      <form onSubmit={save} className="form-stack pipeline-form">
        <Field label="Pipeline name"><TextInput required maxLength={120} value={draft.name} onChange={event => setDraft({ ...draft, name: event.target.value })} placeholder="Daily customer export" /></Field>
        <div className="two-col">
          <div className="route-card"><div className="route-header"><span className="step-number">01</span><div><b>Source</b><small>Where data starts</small></div></div>
            <Field label="Provider"><SelectInput required value={draft.source_provider} onChange={event => choose('source', event.target.value)}><option value="">Choose source</option><ProviderOptions providers={sourceProviders} side="source" /></SelectInput></Field>
            <ConnectionHint providers={sourceProviders} side="source" />
            {draft.source_provider === 'csv' ? <Field label="CSV file" hint={upload ? `${upload.filename} · ${countLabel(upload.row_count, 'row')} · ${countLabel(upload.column_count || upload.columns?.length || 0, 'column')}` : 'UTF-8 CSV, up to 5 MiB'}><TextInput ref={csvPicker} type="file" accept=".csv,text/csv" onChange={event => void onCsv(event.target.files?.[0])} /></Field> : draft.source_provider && <>
              <NamespaceField label={sourceProviders.find(provider => provider.provider === draft.source_provider)?.namespaces_label || 'Namespace'} items={sourceNamespaces} value={draft.source_namespace}
                loading={namespacesLoading.source || (busy && !sourceNamespaces.length)} onChange={value => void loadObjects('source', value)} onRefresh={() => void loadNamespaces('source')} />
              {draft.source_namespace && <Field label={sourceProviders.find(provider => provider.provider === draft.source_provider)?.objects_label || 'Object'}><SelectInput value={draft.source_object} onChange={event => setObject('source', sourceObjects.find(item => item.name === event.target.value))}><option value="">Choose object</option>{sourceObjects.map(object => <option key={object.name} value={object.name}>{object.display_name || object.name}</option>)}</SelectInput></Field>}
              {sourceObjects.length === 0 && draft.source_namespace && <Button type="button" kind="secondary" onClick={() => void loadObjects('source', draft.source_namespace)}>Load objects</Button>}
            </>}
            {['mss', 'mcscop'].includes(draft.source_provider) && <Field label="Source branch"><TextInput value={draft.source_branch || ''} onChange={event => changeSourceBranch(event.target.value)} /></Field>}
            <Button type="button" kind="secondary" disabled={busy || !!sourceTask || (draft.source_provider === 'csv' ? !draft.source_upload_id : !draft.source_object || !draft.source_locator)} onClick={() => void reviewSource()}>{sourceTask === 'uploading' ? 'Uploading…' : sourceTask === 'reviewing' ? 'Reviewing…' : review?.complete ? 'Review source again' : 'Review source schema'}</Button>
          </div>
          <div className="route-connector"><Icon name="arrow" /></div>
          <div className="route-card"><div className="route-header"><span className="step-number step-destination">02</span><div><b>Destination</b><small>Where data lands</small></div></div>
            <Field label="Provider"><SelectInput required value={draft.destination_provider} onChange={event => choose('destination', event.target.value)}><option value="">Choose destination</option><ProviderOptions providers={destinationProviders} side="destination" /></SelectInput></Field>
            <ConnectionHint providers={destinationProviders} side="destination" />
            {draft.destination_provider && <>
              <NamespaceField label={selectedDestination?.namespaces_label || 'Namespace'} items={destinationNamespaces} value={draft.destination_namespace}
                loading={namespacesLoading.destination || (busy && !destinationNamespaces.length)} onChange={value => void loadObjects('destination', value)} onRefresh={() => void loadNamespaces('destination')} />
              {draft.destination_namespace && <Field label={selectedDestination?.objects_label || 'Object'}><SelectInput value={draft.destination_object} onChange={event => { const object = event.target.value === '__new__' ? { name: '__new__' } : destinationObjects.find(item => item.name === event.target.value); setObject('destination', object); }}><option value="">Choose destination object</option>{destinationObjectOptions.map(object => <option key={object.name} value={object.name}>{object.display_name || object.name}</option>)}{canCreate && <option value="__new__">＋ Create a new destination…</option>}</SelectInput></Field>}
              {destinationObjects.length === 0 && draft.destination_namespace && <Button type="button" kind="secondary" onClick={() => void loadObjects('destination', draft.destination_namespace)}>Load objects</Button>}
              {selectedDestination?.dataset_creation && <div className="dataset-create-box"><Button type="button" kind="secondary" onClick={() => setShowDatasetCreate(value => !value)}>{showDatasetCreate ? 'Close dataset setup' : 'Create a Foundry dataset'}</Button>{showDatasetCreate && <><Field label="Parent folder RID"><TextInput value={datasetParentRid} onChange={event => setDatasetParentRid(event.target.value)} placeholder="ri.foundry.main.folder.…" /></Field><Field label="Dataset name"><TextInput maxLength={160} value={datasetName} onChange={event => setDatasetName(event.target.value)} placeholder="Operational exports" /></Field><Button type="button" disabled={busy || !datasetParentRid.trim() || !datasetName.trim()} onClick={() => void createFoundryDataset()}>{busy ? 'Creating…' : 'Create dataset'}</Button></>}{datasetNotice && <Notice tone="success">{datasetNotice}</Notice>}</div>}
              {draft.destination_object === '__new__' && <Field label={['mss', 'mcscop'].includes(draft.destination_provider) ? 'New Parquet file name' : 'New table name'} hint={draft.destination_provider === 'mcscop' ? 'The published output uses Snappy Parquet.' : 'Use letters, numbers, or underscores.'}><TextInput required maxLength={draft.destination_provider === 'databricks' ? 256 : draft.destination_provider === 'mcscop' ? 240 : 63} value={draft.destination_table_new || ''} onChange={event => setDraft((prev: any) => ({ ...prev, destination_table_new: event.target.value }))} /></Field>}
              {['mss', 'mcscop'].includes(draft.destination_provider) && <Field label="Destination branch"><TextInput value={draft.destination_branch || ''} onChange={event => { const branch = event.target.value; invalidateSelection('destination'); setDraft((prev: any) => ({ ...prev, destination_branch: branch, destination_locator: prev.destination_locator ? { ...prev.destination_locator, branch } : null })); }} /></Field>}
            </>}
          </div>
        </div>
        {draft.source_provider && draft.destination_provider && <div className="route-swap"><Button type="button" kind="ghost" disabled={!canSwap} onClick={swapRoute}><Icon name="swap" /> Swap source and destination</Button></div>}
        {draft.destination_provider && <Field label="Write mode"><SelectInput value={draft.write_mode} onChange={event => { const mode = event.target.value; invalidateSelection('destination'); setDraft((prev: any) => ({ ...prev, write_mode: mode, conflict_columns: '' })); }}>{selectedModes.map((mode: string) => <option value={mode} key={mode}>{sentence(mode)}</option>)}</SelectInput></Field>}
        {draft.destination_provider === 'postgres' && draft.write_mode === 'upsert' && draft.destination_object !== '__new__' && <section className="policy-editor"><h3>Upsert key</h3><p className="muted">Select a primary or unique key already present on the PostgreSQL destination.</p><Button type="button" kind="secondary" disabled={!draft.destination_locator || busy} onClick={() => void inspectDestination()}>Review destination keys</Button>{destinationReview && (destinationKeys.length ? <><Field label="Conflict columns"><SelectInput required value={draft.conflict_columns} onChange={event => setDraft({ ...draft, conflict_columns: event.target.value })}><option value="">Choose a unique key</option>{destinationKeys.map((key: string[]) => <option value={key.join(',')} key={key.join(',')}>{key.join(', ')}</option>)}</SelectInput></Field><Field label="When a conflict occurs"><SelectInput value={draft.upsert_action || 'ignore'} onChange={event => setDraft({ ...draft, upsert_action: event.target.value })}><option value="ignore">Keep existing row</option><option value="update">Update existing row</option></SelectInput></Field></> : <Notice tone="danger">The selected table has no primary or unique key for upsert.</Notice>)}</section>}
        {draft.destination_provider === 'postgres' && draft.destination_object === '__new__' && ['append', 'replace'].includes(draft.write_mode) && <section className="policy-editor"><h3>New table key</h3><Field label="Primary key source columns" hint="Comma-separated source columns; leave blank to keep the source key when available."><TextInput value={draft.primary_key_columns || ''} onChange={event => setDraft({ ...draft, primary_key_columns: event.target.value })} /></Field><Field label="Auto-increment key name" hint="Choose this instead of source primary-key columns."><TextInput value={draft.auto_increment_primary_key || ''} onChange={event => setDraft({ ...draft, auto_increment_primary_key: event.target.value })} /></Field></section>}
        {review && <section className="source-review"><div className="panel-heading"><div><div className="eyebrow">SOURCE REVIEW</div><h3>Schema and sensitive-data findings</h3></div><span className="count-badge">{countLabel(review.schema.columns?.length || 0, 'column')}</span></div>
          {review.blockers?.map((message: string) => <Notice key={message} tone="danger">{message}</Notice>)}
          <p className="muted">The scan reports counts and column names only. Choose an action for every finding before saving. A match can be an ordinary ID number: keep the values only after checking that the column holds no Social Security numbers.</p>
          {reviewFindings.length > 0 ? <div className="finding-list">{reviewFindings.map((finding: any, index: number) => <div className="finding-row" key={`${findingKey(finding)}-${index}`}><div><b>{finding.column}</b><small>{finding.source || finding.detector}{finding.markers?.length ? ` · ${finding.markers.join(', ')}` : ''}</small></div><span>{finding.previouslySaved ? 'Previously reviewed' : finding.count == null ? 'Marked' : countLabel(finding.count, 'match', 'matches')}{reviewChanged(finding, decisions) && ' · Changed since you kept it'}</span>{finding.table_level ? <StatusPill status="blocked" /> : <Field label="Action"><SelectInput value={guardrailDecision(finding, decisions)} onChange={event => setDecisions({ ...decisions, [findingKey(finding)]: storedDecision(event.target.value, finding.review_key) })}><option value="">Choose action</option><option value="hash">Hash values</option><option value="remove">Remove column</option>{finding.detector === 'ssn' && <option value="keep">Not sensitive, keep values</option>}{finding.previouslySaved && <option value="no_longer_needed">No longer needed</option>}</SelectInput></Field>}</div>)}</div> : <Notice tone="success">Review complete. No sensitive-data findings were detected.</Notice>}
          {review.schema.columns?.length > 0 && <div className="table-wrap schema-preview"><table><thead><tr><th>Source column</th><th>Detected type</th><th>Destination type</th><th>Nullable</th></tr></thead><tbody>{review.schema.columns.map((column: any) => <tr key={column.name}><td>{column.name}</td><td>{column.data_type || 'Unknown'}</td><td><SelectInput aria-label={`Destination type for ${column.name}`} value={draft.column_type_overrides?.[column.name] || 'auto'} onChange={event => { const overrides = { ...(draft.column_type_overrides || {}) }; if (event.target.value === 'auto') delete overrides[column.name]; else overrides[column.name] = event.target.value; setDraft({ ...draft, column_type_overrides: overrides }); }}><option value="auto">Use detected type</option><option value="text">Text</option><option value="boolean">Boolean</option><option value="smallint">Small integer</option><option value="integer">Integer</option><option value="bigint">Big integer</option><option value="real">Float (32-bit)</option><option value="double">Float (64-bit)</option><option value="decimal">Decimal</option><option value="date">Date</option><option value="timestamp">Timestamp</option><option value="time">Time</option><option value="interval">Interval / duration</option><option value="binary">Binary</option></SelectInput></td><td>{column.nullable ? 'Yes' : 'No'}</td></tr>)}</tbody></table></div>}
        </section>}
        {Boolean(saveError) && <div ref={saveFeedback} tabIndex={-1} className="save-feedback"><ErrorText error={saveError} /></div>}
        <div className="save-bar">
          <p id="save-status" role="status">{saveBlocker || (renameOnly ? 'Only the name changed, so the source needs no new review.' : 'Ready to save.')}</p>
          <Button type="button" kind="ghost" onClick={() => void closeDesigner()}>Cancel</Button>
          <Button disabled={busy || Boolean(saveBlocker)} aria-describedby="save-status">{busy && !saveBlocker ? 'Saving…' : 'Save pipeline'}</Button>
        </div>
      </form>
    </section>}

    {!loaded ? (loading ? <LoadingState /> : <Button kind="secondary" onClick={() => void load()}>Load pipelines again</Button>) : <section className="panel saved-routes">
      <div className="panel-heading">
        <div><div className="eyebrow">SAVED ROUTES</div><h2 ref={listHeading} tabIndex={-1} className="panel-focus-heading">Your pipelines <span className="count-badge">{lastRunFilter ? `${listedItems.length} of ${items.length}` : items.length}</span></h2></div>
        <div className="filter-row">
          {items.length > 0 && <SelectInput aria-label="Last result" value={lastRunFilter} onChange={event => setLastRunFilter(event.target.value)}>
            <option value="">All results</option><option value="failed">Last run failed</option><option value="active">Running now</option><option value="succeeded">Last run succeeded</option><option value="never">Never run</option>
          </SelectInput>}
          <Button kind="secondary" aria-expanded={archived} onClick={() => selectPipeline(archived ? null : deletedHistory, true)}>Deleted pipeline runs</Button>
          <Button kind="secondary" disabled={loading} onClick={() => void load()}>Refresh</Button>
        </div>
      </div>
      {items.length === 0 ? <Empty title="No pipelines yet" detail="Create a route between a configured source and destination to begin." />
        : listedItems.length === 0 ? <div className="empty-state"><h3>No pipelines match this filter</h3><Button kind="secondary" onClick={() => setLastRunFilter('')}>Show all pipelines</Button></div>
        : <div className="table-wrap"><table>
          <thead><tr><th>Pipeline</th><th>Source</th><th>Destination</th><th>Last run</th><th>Updated</th><th><span className="visually-hidden">Actions</span></th></tr></thead>
          <tbody>{listedItems.map(item => {
            const last = lastRun(item);
            return <tr key={item.id} className={selected?.id === item.id ? 'row-selected' : ''}>
              <td><button className="table-primary" onClick={() => selectPipeline(item.id, true)}>{item.name}</button></td>
              <td><ProviderBadge provider={item.source_provider} /></td>
              <td><ProviderBadge provider={item.destination_provider} /></td>
              <td>{last ? <button className="last-run" title={last.error_summary || undefined} aria-label={`Open last run of ${item.name}: ${statusLabel(last.status)}`} onClick={() => openRun(last.id)}><StatusPill status={last.status} /><small>{formatTime(last.finished_at || last.queued_at)}</small>{item.has_active_run && !activeRunStatuses.includes(last.status) && <small>An earlier run is still active</small>}</button> : <span className="muted">Never run</span>}</td>
              <td className="nowrap">{new Date(item.updated_at).toLocaleDateString()}</td>
              <td className="row-actions"><Button kind="secondary" disabled={busy} onClick={() => void start(item)}>Run</Button><Button kind="ghost" disabled={busy} onClick={() => void edit(item)}>Edit</Button><RowMenu label={`More actions for ${item.name}`}>
                <button type="button" onClick={() => selectPipeline(item.id, true)}>Show run history</button>
                <button type="button" className="menu-danger" aria-label={`Delete ${item.name}`} onClick={() => void remove(item)}>Delete pipeline</button>
              </RowMenu></td>
            </tr>;
          })}</tbody>
        </table></div>}
    </section>}
    {selectedId && <section className="panel history-panel"><div className="panel-heading"><div><div className="eyebrow">RUN HISTORY · {archived ? 'Deleted pipelines' : selected.name}</div><h2>{archived ? 'Transfers from deleted pipelines' : 'Recent transfers'}</h2>{selected && <small>Write mode: {sentence(selected.write_mode)} · Pipeline ID <span className="mono">{selected.id}</span></small>}</div><Button kind="secondary" onClick={() => setHistoryRefresh(current => current + 1)}>Refresh history</Button></div>{currentHistory?.error ? <ErrorText error={currentHistory.error} /> : !history ? <LoadingState /> : history.items.length === 0 ? <Empty title="No transfers yet" detail={archived ? 'No transfers from deleted pipelines.' : 'Runs started from this pipeline will appear here.'} /> : <><div className="table-wrap"><table><thead><tr>{archived && <th>Destination / run</th>}<th>Status</th><th>Started</th><th>Duration</th><th>Rows loaded</th><th>Destination</th><th><span className="visually-hidden">Actions</span></th></tr></thead><tbody>{history.items.map((entry: any) => <tr key={entry.id}>{archived && <td className="archive-destination">{entry.destination_endpoint?.object_label || 'Unavailable'}<small className="subcell">{entry.id.slice(0, 8)}</small></td>}<td><StatusPill status={entry.status} /></td><td className="nowrap"><Time value={entry.started_at || entry.queued_at} /></td><td className="nowrap">{entry.started_at && entry.finished_at ? durationLabel(entry.started_at, entry.finished_at) : '—'}</td><td>{entry.data_impact === 'rolled_back' ? '0' : entry.loaded_rows_measured ? wholeNumber(entry.loaded_rows) : '—'}</td><td>{impactLabels[entry.data_impact] || '—'}</td><td><Button kind="secondary" onClick={() => openRun(entry.id)}>Open</Button></td></tr>)}</tbody></table></div><div className="pagination-row"><Button kind="ghost" disabled={history.page <= 1} onClick={() => setHistoryPage(history.page - 1)}>Previous</Button><span>Page {history.page} of {history.pages} · {countLabel(history.total, 'run')}</span><Button kind="ghost" disabled={history.page >= history.pages} onClick={() => setHistoryPage(history.page + 1)}>Next</Button></div></>}</section>}
  </>;
}
function NamespaceField({ label, items, value, loading, onChange, onRefresh }: {
  label: string; items: any[]; value: string; loading: boolean; onChange: (value: string) => void; onRefresh: () => void;
}) {
  const listed = items.some(item => item.name === value);
  const name = label.toLowerCase();
  return <div className="field-with-action">
    <Field label={label}><SelectInput value={value} disabled={loading} onChange={event => onChange(event.target.value)}>
      <option value="">{loading ? `Loading ${name}s…` : items.length ? `Choose a ${name}` : `No ${name}s found`}</option>
      {value && !listed && <option value={value}>Saved {name}</option>}
      {items.map(item => <option key={item.name} value={item.name}>{item.display_name || item.name}</option>)}
    </SelectInput></Field>
    <button type="button" className="icon-button" aria-label={`Refresh ${name} list`} title={`Refresh ${name} list`} disabled={loading} onClick={onRefresh}><Icon name="refresh" /></button>
  </div>;
}
function ProviderOptions({ providers, side }: { providers: any[]; side: RouteSide }) {
  return <>{providers.map(provider => {
    const ready = providerReady(provider, side);
    return <option key={provider.provider} value={provider.provider} disabled={!ready}>{provider.label}{ready ? '' : ' (not connected)'}</option>;
  })}</>;
}
function ConnectionHint({ providers, side }: { providers: any[]; side: RouteSide }) {
  if (providers.every(provider => providerReady(provider, side))) return null;
  return <small>To use another provider, <Link to="/security">set up its connection</Link>.</small>;
}
type GuardrailSelection = { detector: string; column: string; action: string; source_key?: string; review_key?: string };
// A keep decision covers only the matched values that were reviewed, so it carries their key.
function storedDecision(action: string, reviewKey?: string) { return action === 'keep' ? `keep:${reviewKey || ''}` : action; }
function findingKey(finding: { detector?: string; column?: string }) { return `${finding.detector || ''}::${finding.column || ''}`; }
function guardrailDecision(
  finding: { detector: string; column: string; previouslySaved?: boolean; review_key?: string },
  decisions: Record<string, string>,
) {
  const decision = decisions[findingKey(finding)];
  if (decision === 'hash' || decision === 'remove') return decision;
  if (finding.detector === 'ssn' && decision === storedDecision('keep', finding.review_key)) return 'keep';
  return decision === 'no_longer_needed' && finding.previouslySaved ? decision : '';
}
function reviewChanged(finding: { detector: string; column: string; review_key?: string }, decisions: Record<string, string>) {
  return Boolean(decisions[findingKey(finding)]?.startsWith('keep:')) && guardrailDecision(finding, decisions) !== 'keep';
}
function maxSequence(events: any[]) { return events.reduce((sequence, event) => Math.max(sequence, Number(event.sequence) || 0), 0); }
function mergeRunEvents(existing: any[], incoming: any[]) { return [...new Map([...existing, ...incoming].map(event => [event.sequence, event])).values()].sort((left: any, right: any) => left.sequence - right.sequence); }

const transferStages = [
  { status: 'queued', label: 'Queue' },
  { status: 'validating', label: 'Validate' },
  { status: 'extracting', label: 'Extract' },
  { status: 'loading', label: 'Load' },
  { status: 'verifying', label: 'Verify' },
];

function TransferStages({ status }: { status: string }) {
  const current = status === 'succeeded' ? transferStages.length : transferStages.findIndex(stage => stage.status === status);
  if (current < 0) return null;
  return <ol className="transfer-stages" aria-label="Transfer stages">
    {transferStages.map((stage, index) => <li key={stage.status}
      data-state={index < current ? 'complete' : index === current ? 'current' : 'waiting'}
      aria-current={index === current ? 'step' : undefined}>
      <span className="transfer-stage-marker" aria-hidden="true">{index < current && <Icon name="check" />}</span>
      <span>{stage.label}</span>
      <small>{index < current ? 'Complete' : index === current ? 'Current' : 'Waiting'}</small>
    </li>)}
  </ol>;
}

const runHeadings: Record<string, string> = {
  queued: 'Transfer queued',
  validating: 'Checking the route',
  extracting: 'Reading the source',
  loading: 'Loading rows',
  verifying: 'Verifying the result',
  succeeded: 'Transfer succeeded',
  failed: 'Transfer failed',
  failed_needs_reconciliation: 'Transfer failed, destination needs review',
  cancelled: 'Transfer cancelled',
  blocked: 'Transfer blocked',
};
const impactLabels: Record<string, string> = {
  not_applicable: 'Not applicable',
  unchanged: 'Not changed',
  rolled_back: 'Rolled back',
  changed: 'Changed',
  uncertain: 'May have changed',
  verified: 'Verified',
};
const impactSentences: Record<string, string> = {
  unchanged: 'The destination was not changed.',
  rolled_back: '0 rows kept. The destination is as it was before the run.',
  changed: 'The destination was changed.',
  uncertain: 'The destination may have changed. Check it before you run this again.',
};
const wholeNumber = (value: string) => BigInt(value).toLocaleString();
function runOutcome(run: any) {
  const result = run.status === 'succeeded'
    ? (run.loaded_rows_measured ? `${countLabel(run.loaded_rows, 'row')} loaded.` : 'All rows loaded.')
    : impactSentences[run.data_impact] || '';
  const time = !run.finished_at ? ''
    : run.started_at ? `Finished ${formatTime(run.finished_at)} after ${durationLabel(run.started_at, run.finished_at)}.`
    : `Finished ${formatTime(run.finished_at)}.`;
  return [result, time].filter(Boolean).join(' ');
}

function verificationLabel(status: string, level: string | undefined, terminal: boolean) {
  if (status === 'failed_needs_reconciliation') return 'Needs review';
  if (status === 'succeeded') {
    if (level === 'exact') return 'Exact';
    if (level === 'provider_write_count') return 'Provider-reported count';
    return 'Details unavailable';
  }
  if (terminal) return 'Not completed';
  return status === 'verifying' ? 'In progress' : 'Awaiting verification';
}

function Metric({label,value}:{label:string;value:string}) { return <div className="metric"><small>{label}</small><b>{value}</b></div>; }
function ProviderBadge({provider}:{provider:string}) { return <span className={`provider-badge provider-${provider}`}><i />{providerName(provider)}</span>; }

function ActionFeedback({ error, notice }: { error: unknown; notice: string }) {
  const feedback = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (error || notice) {
      feedback.current?.focus({ preventScroll: true });
      feedback.current?.scrollIntoView({ block: 'nearest' });
    }
  }, [error, notice]);
  if (!error && !notice) return null;
  return <div ref={feedback} tabIndex={-1} className="action-feedback">
    {error ? <ErrorText error={error} /> : <Notice tone="success">{notice}</Notice>}
  </div>;
}

function ConnectionsPage() {
  const confirm = useConfirm();
  const [feedbackProvider, setFeedbackProvider] = useState('');
  function beginAction(provider: string, key = provider) {
    setBusy(key);
    setFeedbackProvider(provider);
    setError(null);
    setNotice('');
  }
  const [items, setItems] = useState<any[]>([]);
  const [attempts, setAttempts] = useState<any[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<unknown>(null);
  const [loadError, setLoadError] = useState<unknown>(null);
  const [busy, setBusy] = useState('');
  const [values, setValues] = useState<Record<string, Record<string, string>>>({});
  const [clears, setClears] = useState<Record<string, string[]>>({});
  const [replaceAll, setReplaceAll] = useState<Record<string, boolean>>({});
  const [notice, setNotice] = useState('');
  const starting = attempts.some(attempt => attempt.status === 'starting');
  async function load() {
    try {
      const [connections, compute] = await Promise.all([
        api<{ items: any[] }>('/connections'), api<{ items: any[] }>('/connections/databricks/compute-attempts'),
      ]);
      setItems(connections.items); setAttempts(compute.items); setLoadError(null);
    } catch (e) { setLoadError(e); }
    finally { setLoading(false); }
  }
  useEffect(() => { void load(); }, []);
  useEffect(() => {
    if (!starting) return;
    const timer = window.setTimeout(() => void load(), 4000);
    return () => window.clearTimeout(timer);
  }, [attempts, starting]);
  function setField(provider: string, field: string, value: string) {
    setValues(current => ({ ...current, [provider]: { ...current[provider], [field]: value } }));
    setClears(current => ({ ...current, [provider]: (current[provider] || []).filter(name => name !== field) }));
  }
  function setFieldCleared(provider: string, field: string, checked: boolean) {
    setClears(current => ({ ...current, [provider]: checked ? [...new Set([...(current[provider] || []), field])] : (current[provider] || []).filter(name => name !== field) }));
    if (checked) setValues(current => ({ ...current, [provider]: { ...current[provider], [field]: '' } }));
  }
  function fieldValue(item: any, field: any) {
    const defaultValue = !item.configured && field.required ? field.default : '';
    return values[item.provider]?.[field.name] ?? defaultValue ?? '';
  }
  function requiredFieldsPresent(item: any) {
    return item.fields.filter((field: any) => field.required).every((field: any) =>
      item.configured && item.edit_hints?.readable && field.present
        ? true
        : Boolean(fieldValue(item, field).trim()),
    );
  }
  function hasEdits(item: any) {
    return Object.values(values[item.provider] || {}).some(value => value.trim())
      || (clears[item.provider] || []).length > 0
      || Boolean(replaceAll[item.provider]);
  }
  async function save(item: any) {
    beginAction(item.provider);
    try {
      await put(`/connections/${encodeURIComponent(item.provider)}`, {
        revision: item.revision,
        changes: values[item.provider] || {},
        clear_fields: clears[item.provider] || [],
        replace_all: Boolean(replaceAll[item.provider]),
      });
      setNotice(`${item.label} connection settings saved.`); setValues(current => ({ ...current, [item.provider]: {} })); await load();
      setClears(current => ({ ...current, [item.provider]: [] }));
      setReplaceAll(current => ({ ...current, [item.provider]: false }));
    } catch (e) { setError(e); } finally { setBusy(''); }
  }
  async function test(item: any) {
    beginAction(item.provider);
    try { const result = await post<any>(`/connections/${encodeURIComponent(item.provider)}/test`, {}); setNotice(result.message || `${item.label} connection checked.`); await load(); }
    catch (e) { setError(e); } finally { setBusy(''); }
  }
  async function remove(item: any) {
    if (!await confirm({ title: `Delete the saved ${item.label} credentials?`, message: 'Pipelines that use this connection can’t run until you add new credentials.', action: 'Delete credentials', danger: true })) return;
    beginAction(item.provider);
    try { await del(`/connections/${encodeURIComponent(item.provider)}`); setNotice(`${item.label} credentials deleted.`); await load(); }
    catch (e) { setError(e); } finally { setBusy(''); }
  }
  async function startCompute() {
    beginAction('databricks', 'databricks-compute');
    try {
      const result = await post<any>('/connections/databricks/compute/start', {});
      setNotice(result.outcome === 'already_running' ? 'Databricks compute is already SQL-ready.' : result.outcome === 'already_starting' ? 'A readiness check for Databricks compute is already in progress.' : result.outcome === 'start_uncertain' ? 'The start response was unclear; Data Mover will continue checking readiness.' : 'Databricks accepted the start request. Readiness checks will continue in the background.');
      await load();
    } catch (e) { setError(e); } finally { setBusy(''); }
  }
  async function computeAction(id: string, action: 'cancel' | 'resume') {
    beginAction('databricks', `compute:${id}`);
    try {
      const result = await post<any>(`/connections/databricks/compute/${encodeURIComponent(id)}/${action}`, {});
      setNotice(action === 'cancel' ? 'Readiness checks stopped. Databricks compute was not stopped.' : result.outcome === 'timed_out' ? 'The original startup deadline expired; check compute before starting another attempt.' : 'Readiness checks resumed using the original startup deadline.');
      await load();
    } catch (e) { setError(e); } finally { setBusy(''); }
  }
  const computeAttempts = attempts;
  return <>
    <PageTitle eyebrow="WORKSPACE SETTINGS" title="Connections" description="Manage encrypted provider credentials, runtime readiness, and connection health." />
    <ErrorText error={loadError} />
    {loading ? <LoadingState /> : <div className="connection-grid">{items.map(item => <section className="panel connection-card" key={item.provider}>
      <div className="connection-top"><div className={`provider-logo provider-${item.provider}`}>{item.mark || item.provider.slice(0, 2).toUpperCase()}</div><div><h2>{item.label}</h2><small>{item.configured ? 'Credentials saved securely' : 'Not configured'}</small></div><StatusPill status={item.status} /></div>
      {item.status_message && <p className="connection-message">{item.status_message}</p>}
      {item.runtime_status && <p className="connection-message">Runtime: <b>{statusLabel(item.runtime_status.toLowerCase())}</b></p>}
      {item.token_expires_at && <p className="connection-message">Token expires {formatTime(item.token_expires_at)} · {item.token_expiry_source || 'expiry source unknown'}</p>}
      {item.checked_at && <small className="checked-date">Last checked {formatTime(item.checked_at)}</small>}
      {item.configured && <Button kind="secondary" disabled={busy !== ''} onClick={() => void test(item)}>Test connection</Button>}
      <details className="connection-editor" onToggle={event => { if (event.currentTarget.open) event.currentTarget.closest('section')?.scrollIntoView({ block: 'nearest' }); }}>
        <summary>{item.configured ? 'Edit credentials' : 'Set up connection'}</summary>
      {item.setup_hint && <details className="connection-help"><summary>Where to find connection details</summary><p>{item.setup_hint}</p></details>}
      {item.configured && !item.edit_hints?.readable && <Notice tone="danger">The saved values cannot be read. Re-enter the required fields and select “Replace entire connection” to securely replace them.</Notice>}
      {item.configured && item.edit_hints?.readable && <p className="connection-message">Saved values stay hidden. Leave a field blank to keep what is saved.</p>}
      <div className="form-stack connection-fields">{item.fields.map((field: any) => <div className="connection-field" key={field.name}>
        <Field label={field.label} hint={field.options.length && !field.present ? field.placeholder : undefined}>
          {field.options.length ? <SelectInput value={fieldValue(item, field)} required={field.required && (!item.configured || !item.edit_hints?.readable || !field.present)} onChange={event => setField(item.provider, field.name, event.target.value)}><option value="">{item.configured ? (field.name === 'startup_policy' && item.edit_hints?.startup_policy ? `Keep saved: ${item.edit_hints.startup_policy === 'allow_start' ? 'Allow automatic startup' : 'Start manually'}` : field.present ? 'Keep saved value' : 'Leave unchanged') : 'Select an option'}</option>{field.options.map((option: any) => <option key={option.value} value={option.value}>{option.label}</option>)}</SelectInput> : <TextInput type={field.input_type === 'password' ? 'password' : field.input_type === 'url' ? 'url' : field.input_type === 'date' ? 'date' : 'text'} placeholder={item.configured && field.present ? 'Saved' : field.placeholder} autoComplete={item.configured ? 'off' : field.autocomplete || 'off'} required={field.required && (!item.configured || !item.edit_hints?.readable || !field.present)} value={fieldValue(item, field)} onChange={event => setField(item.provider, field.name, event.target.value)} />}
        </Field>
        {item.configured && item.edit_hints?.readable && field.present && !field.required && !field.options.length && <label className="connection-clear"><input type="checkbox" checked={(clears[item.provider] || []).includes(field.name)} onChange={event => setFieldCleared(item.provider, field.name, event.target.checked)} />{field.name === 'token_expires_at' ? 'Clear entered expiry' : field.default ? 'Reset to default' : 'Clear saved value'}</label>}
      </div>)}</div>
      {item.configured && !item.edit_hints?.readable && <label className="connection-clear replace-connection"><input type="checkbox" checked={Boolean(replaceAll[item.provider])} onChange={event => setReplaceAll(current => ({ ...current, [item.provider]: event.target.checked }))} />Replace entire connection</label>}
      <div className="connection-actions"><Button disabled={busy !== '' || !requiredFieldsPresent(item) || (item.configured && !item.edit_hints?.readable && !replaceAll[item.provider]) || (item.configured && item.edit_hints?.readable && !hasEdits(item))} onClick={() => void save(item)}>{busy === item.provider ? 'Saving…' : item.configured ? 'Save changes' : 'Save connection'}</Button>{item.configured && <Button kind="ghost" disabled={busy !== ''} onClick={() => void remove(item)}>Delete</Button>}</div>
      </details>
      {item.provider === 'databricks' && item.configured && <details className="compute-panel"><summary>Start and monitor compute</summary><p className="muted">Starting compute is an explicit provider action. Stopping readiness checks never stops the cluster.</p><Button disabled={busy !== '' || starting} onClick={() => void startCompute()}>{busy === 'databricks-compute' ? 'Submitting…' : starting ? 'Readiness check active' : 'Start compute and check readiness'}</Button>{computeAttempts.map(attempt => <div className="compute-attempt" key={attempt.id}><div><StatusPill status={attempt.status} /><b>{statusLabel(attempt.last_state.toLowerCase())}</b><small>Requested {formatTime(attempt.requested_at)} · checked {countLabel(attempt.poll_count, 'time')}</small>{attempt.error_summary && <small>{attempt.error_summary}</small>}</div><div>{attempt.status === 'starting' && <Button kind="secondary" disabled={busy !== ''} onClick={() => void computeAction(attempt.id, 'cancel')}>Stop checks</Button>}{attempt.status === 'cancelled' && <Button kind="secondary" disabled={busy !== ''} onClick={() => void computeAction(attempt.id, 'resume')}>Resume checks</Button>}</div></div>)}</details>}
      {feedbackProvider === item.provider && <ActionFeedback error={error} notice={notice} />}
    </section>)}</div>}
  </>;
}

function ProfilePage() {
  type FeedbackArea = 'profile' | 'sessions' | 'password';
  const [feedbackArea, setFeedbackArea] = useState<FeedbackArea | null>(null);
  function beginAction(area: FeedbackArea) {
    setFeedbackArea(area);
    setNotice('');
    setError(null);
  }
  const { refresh } = useSession();
  const [data, setData] = useState<any>(null);
  const [sessions, setSessions] = useState<any[]>([]);
  const [activity, setActivity] = useState<any[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<unknown>(null);
  const [loadError, setLoadError] = useState<unknown>(null);
  const [notice, setNotice] = useState('');
  const [busy, setBusy] = useState(false);
  const [password, setPassword] = useState({ current_password: '', new_password: '', password_confirm: '' });
  async function load() {
    setLoading(true);
    setLoadError(null);
    try {
      const [account, sessionResult, activityResult] = await Promise.all([api<any>('/account'), api<any>('/account/sessions'), api<any>('/account/activity')]);
      setData(account); setSessions(sessionResult.items); setActivity(activityResult.items);
    } catch (e) { setLoadError(e); } finally { setLoading(false); }
  }
  useEffect(() => { void load(); }, []);
  async function save(event: React.FormEvent) {
    event.preventDefault(); setBusy(true); beginAction('profile');
    try { const result = await patch<any>('/account', data.user); setData({ ...data, user: result.user }); await refresh(); setNotice('Profile updated.'); }
    catch (e) { setError(e); } finally { setBusy(false); }
  }
  async function revoke(id: string) {
    setBusy(true); beginAction('sessions');
    try { await del(`/account/sessions/${encodeURIComponent(id)}`); await load(); setNotice('Session revoked.'); }
    catch (e) { setError(e); } finally { setBusy(false); }
  }
  async function changePassword(event: React.FormEvent) {
    event.preventDefault(); setBusy(true); beginAction('password');
    try { await post('/account/password', password); setPassword({ current_password: '', new_password: '', password_confirm: '' }); await refresh(); setNotice('Password updated. Sign in again with the new password.'); }
    catch (e) { setError(e); } finally { setBusy(false); }
  }
  return <>
    <PageTitle eyebrow="PERSONAL SETTINGS" title="Account" description="Update your profile, review account activity, manage signed-in browsers, and change your password." />
    <ErrorText error={loadError} />
    {loading ? <LoadingState /> : !data ? <Button kind="secondary" onClick={() => void load()}>Retry loading Account</Button> : <div className="account-grid">
      <section className="panel"><div className="eyebrow">PROFILE</div><h2>Personal details</h2><form className="form-stack" onSubmit={save}><Field label="Email"><TextInput disabled value={data.user.email} /></Field><Field label="Full name"><TextInput value={data.user.full_name || ''} onChange={event => setData({ ...data, user: { ...data.user, full_name: event.target.value } })} /></Field><Field label="Organization"><TextInput value={data.user.organization || ''} onChange={event => setData({ ...data, user: { ...data.user, organization: event.target.value } })} /></Field><Field label="Job title"><TextInput value={data.user.job_title || ''} onChange={event => setData({ ...data, user: { ...data.user, job_title: event.target.value } })} /></Field><Field label="Phone"><TextInput value={data.user.phone || ''} onChange={event => setData({ ...data, user: { ...data.user, phone: event.target.value } })} /></Field><Button disabled={busy}>{busy ? 'Saving…' : 'Save profile'}</Button></form>
        {feedbackArea === 'profile' && <ActionFeedback error={error} notice={notice} />}
      </section>
      <section className="panel"><div className="eyebrow">SECURITY</div><h2>Active sessions</h2><p className="muted">Revoke a browser you no longer use.</p>{sessions.length === 0 ? <Empty title="No active sessions" detail="Your active browser sessions will appear here." /> : <div className="session-list">{sessions.map((item: any) => <div className="session-item" key={item.id}><span className="session-icon"><Icon name="device" /></span><div><div className="session-name"><b title={item.user_agent || undefined}>{browserName(item.user_agent || '')}</b>{item.current && <span className="current-tag">This device</span>}</div><small>{item.source_ip || 'Network address unavailable'} · Last used {formatTime(item.last_seen_at)}</small></div>{!item.current && <Button kind="ghost" disabled={busy} onClick={() => void revoke(item.id)}>Revoke</Button>}</div>)}</div>}
        {feedbackArea === 'sessions' && <ActionFeedback error={error} notice={notice} />}
      </section>
      <section className="panel"><div className="eyebrow">SECURITY ACTIVITY</div><h2>Recent account events</h2>{activity.length === 0 ? <p className="muted">No recent account-security events.</p> : <div className="session-list">{activity.map((item: any) => <div className="session-item" key={item.id}><span className="session-icon"><Icon name="audit" /></span><div><b>{accountEventLabel(item.event_type)}</b><small title={item.request_id ? `Reference ${item.request_id}` : undefined}>{formatTime(item.occurred_at)}{item.outcome && item.outcome !== 'success' ? ` · ${statusLabel(item.outcome)}` : ''}</small></div></div>)}</div>}</section>
      {data.local_password && <section className="panel"><div className="eyebrow">CREDENTIALS</div><h2>Change password</h2><form className="form-stack" onSubmit={changePassword}><Field label="Current password"><TextInput type="password" autoComplete="current-password" value={password.current_password} onChange={event => setPassword({ ...password, current_password: event.target.value })} /></Field><Field label="New password"><TextInput aria-describedby="password-rule" type="password" autoComplete="new-password" value={password.new_password} onChange={event => setPassword({ ...password, new_password: event.target.value })} /></Field><PasswordRule /><Field label="Confirm new password"><TextInput type="password" autoComplete="new-password" value={password.password_confirm} onChange={event => setPassword({ ...password, password_confirm: event.target.value })} /></Field><Button disabled={busy}>{busy ? 'Updating…' : 'Update password'}</Button></form>
        {feedbackArea === 'password' && <ActionFeedback error={error} notice={notice} />}
      </section>}
    </div>}
  </>;
}

function AdminUsersPage() {
  const session = useSession();
  const confirm = useConfirm();
  const [items, setItems] = useState<any[]>([]);
  const [invitations, setInvitations] = useState<any[]>([]);
  const [q, setQ] = useState('');
  const [status, setStatus] = useState('');
  const [page, setPage] = useState(1);
  const [pageInfo, setPageInfo] = useState({ page: 1, pages: 1, total: 0 });
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<unknown>(null);
  const [email, setEmail] = useState('');
  const [inviteRole, setInviteRole] = useState('user');
  const [notice, setNotice] = useState('');
  const [busy, setBusy] = useState('');
  const [promotionTarget, setPromotionTarget] = useState<any | null>(null);
  const [promotionRetryAllowed, setPromotionRetryAllowed] = useState(true);
  const [promotionError, setPromotionError] = useState<unknown>(null);
  const promotionDialog = useRef<HTMLElement>(null);
  const promotionCancel = useRef<HTMLButtonElement>(null);
  const promotionOpener = useRef<HTMLButtonElement | null>(null);
  const promotionFeedback = useRef<HTMLDivElement>(null);
  const directoryHeading = useRef<HTMLHeadingElement>(null);

  async function load(selectedPage = page) {
    setLoading(true); setError(null);
    try {
      const [users, invites] = await Promise.all([
        api<any>(`/admin/users?q=${encodeURIComponent(q)}&status_filter=${encodeURIComponent(status)}&page=${selectedPage}`),
        api<{ items: any[] }>('/admin/invitations'),
      ]);
      setItems(users.items); setInvitations(invites.items); setPageInfo({ page: users.page, pages: users.pages, total: users.total });
      return users.items as any[];
    } catch (e) { setError(e); return null; } finally { setLoading(false); }
  }
  useEffect(() => { void load(1); }, []);
  async function invite(event: React.FormEvent) {
    event.preventDefault();
    if (inviteRole === 'administrator' && !await confirm({ title: `Invite ${email} as an administrator?`, message: 'This grants access to user management, invitations, and organization-wide audit records.', action: 'Send administrator invite' })) return;
    setBusy('invite'); setError(null);
    try { await post('/admin/invitations', { email, role_name: inviteRole }); setNotice(`Invitation sent to ${email} as ${inviteRole === 'administrator' ? 'Administrator' : 'User'}.`); setEmail(''); setInviteRole('user'); await load(page); }
    catch (e) { setError(e); } finally { setBusy(''); }
  }
  async function userAction(user: any, action: 'approve' | 'deny' | 'toggle') {
    if (action === 'deny' && !await confirm({ title: `Deny access for ${user.email}?`, message: 'Their account request will be refused.', action: 'Deny access', danger: true })) return;
    if (action === 'toggle' && user.status === 'active' && !await confirm({ title: `Disable ${user.email}?`, message: 'They will be signed out everywhere and can’t sign in until you enable the account again.', action: 'Disable account', danger: true })) return;
    setBusy(`${action}:${user.id}`); setError(null); setNotice('');
    try {
      await post(`/admin/users/${encodeURIComponent(user.id)}/action`, { action });
      setNotice(action === 'approve' ? `Approved ${user.email}.` : action === 'deny' ? `Denied ${user.email}.` : user.status === 'active' ? `Disabled ${user.email}; active sessions were revoked.` : `Enabled ${user.email}.`);
      await load(page);
    } catch (e) { setError(e); } finally { setBusy(''); }
  }
  function closePromotion() {
    setPromotionTarget(null);
    setPromotionError(null);
    requestAnimationFrame(() => promotionOpener.current?.focus());
  }
  function openPromotion(user: any, opener: HTMLButtonElement) {
    promotionOpener.current = opener;
    setPromotionRetryAllowed(true);
    setPromotionError(null);
    setPromotionTarget(user);
  }
  async function promoteTarget() {
    if (!promotionTarget || busy) return;
    const target = promotionTarget;
    setBusy(`promote:${target.id}`);
    setError(null);
    setNotice('');
    setPromotionError(null);
    try {
      await post(`/admin/users/${encodeURIComponent(target.id)}/promote`, {});
      setPromotionTarget(null);
      setNotice(`The account is now an administrator. ${target.email} must sign in again.`);
      await load(page);
      requestAnimationFrame(() => directoryHeading.current?.focus());
    } catch (error) {
      if (error instanceof ApiError && error.status === 0) {
        setPromotionRetryAllowed(false);
        const refreshedUsers = await load(page);
        const refreshedTarget = refreshedUsers?.find((user: any) => user.id === target.id);
        if (refreshedTarget?.roles.includes('administrator')) {
          setPromotionTarget(null);
          setNotice(`The account is now an administrator. ${target.email} must sign in again.`);
          requestAnimationFrame(() => directoryHeading.current?.focus());
        } else {
          if (refreshedTarget) {
            setPromotionTarget(refreshedTarget);
            setPromotionRetryAllowed(refreshedTarget.status === 'active' && refreshedTarget.verified && !refreshedTarget.roles.includes('administrator'));
          }
          setPromotionError(new ApiError(
            refreshedTarget?.status === 'active' && refreshedTarget.verified && !refreshedTarget.roles.includes('administrator')
              ? 'The response was lost. The directory has been refreshed and this account is still eligible. Review its current status before retrying.'
              : refreshedTarget
                ? 'The response was lost. The directory has been refreshed, and this account no longer meets the promotion requirements.'
                : 'The response was lost. Refresh the directory and verify the account status before retrying.',
            0,
          ));
        }
      } else {
        setPromotionError(error);
      }
    } finally {
      setBusy('');
    }
  }
  useEffect(() => {
    if (!promotionTarget) return;
    if (busy) promotionDialog.current?.focus();
    else promotionCancel.current?.focus();
    function handleDialogKeys(event: KeyboardEvent) {
      if (event.key === 'Escape') {
        event.preventDefault();
        if (!busy) closePromotion();
        return;
      }
      if (event.key !== 'Tab') return;
      const dialog = promotionDialog.current;
      if (!dialog) return;
      const controls = Array.from(dialog.querySelectorAll<HTMLElement>('button:not(:disabled)'));
      if (controls.length === 0) {
        event.preventDefault();
        dialog.focus();
        return;
      }
      const first = controls[0];
      const last = controls[controls.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    }
    document.addEventListener('keydown', handleDialogKeys);
    return () => document.removeEventListener('keydown', handleDialogKeys);
  }, [promotionTarget, busy]);
  useEffect(() => {
    if (promotionError) requestAnimationFrame(() => promotionFeedback.current?.focus());
  }, [promotionError]);
  async function revokeInvitation(invitation: any) {
    if (!await confirm({ title: `Revoke the invitation for ${invitation.email}?`, message: 'The link in their email will stop working.', action: 'Revoke invitation', danger: true })) return;
    setBusy(`invite:${invitation.id}`); setError(null);
    try { await del(`/admin/invitations/${encodeURIComponent(invitation.id)}`); setNotice(`Invitation for ${invitation.email} revoked.`); await load(page); }
    catch (e) { setError(e); } finally { setBusy(''); }
  }
  function applyFilter() { setPage(1); void load(1); }
  const selfId = session.value?.user?.id;
  return <>
    <PageTitle eyebrow="ADMINISTRATION" title="Team" description="Review account requests, issue invitations, and manage member access." />
    <ErrorText error={error} />{notice && <Notice tone="success">{notice}</Notice>}
    <section className="panel invite-panel"><div><div className="eyebrow">INVITE A MEMBER</div><h2>Send an invitation</h2><p className="muted">The recipient receives a time-limited account setup link.</p></div><form className="inline-form" onSubmit={invite}><TextInput aria-label="Invitee email" type="email" required placeholder="colleague@organization.gov" value={email} onChange={event => setEmail(event.target.value)} /><SelectInput aria-label="Invitation role" value={inviteRole} onChange={event => setInviteRole(event.target.value)}><option value="user">User</option><option value="administrator">Administrator</option></SelectInput><Button disabled={busy === 'invite'}>{busy === 'invite' ? 'Sending…' : 'Send invite'}</Button></form></section>
    <section className="panel"><div className="panel-heading"><div><div className="eyebrow">DIRECTORY</div><h2 ref={directoryHeading} tabIndex={-1}>Accounts <span className="count-badge">{pageInfo.total}</span></h2></div><div className="filter-row"><TextInput aria-label="Search name or email" placeholder="Search name or email" value={q} onChange={event => setQ(event.target.value)} onKeyDown={event => event.key === 'Enter' && applyFilter()} /><SelectInput aria-label="Account status" value={status} onChange={event => setStatus(event.target.value)}><option value="">All statuses</option><option value="active">Active</option><option value="pending">Pending</option><option value="disabled">Disabled</option></SelectInput><Button kind="secondary" onClick={applyFilter}>Filter</Button></div></div>
      {loading ? <LoadingState /> : <><div className="table-wrap"><table><thead><tr><th>Member</th><th>Status</th><th>Verification</th><th>Roles</th><th>Joined</th><th>Actions</th></tr></thead><tbody>{items.map(user => <tr key={user.id}><td><b>{user.full_name || user.email}</b><small className="subcell">{user.email}</small></td><td><StatusPill status={user.status} /></td><td>{user.verified ? 'Verified' : 'Pending'}</td><td>{user.roles.map(sentence).join(', ')}</td><td>{new Date(user.created_at).toLocaleDateString()}</td><td className="admin-actions">
        {user.status === 'pending' && <><Button kind="secondary" disabled={!user.verified || busy !== ''} onClick={() => void userAction(user, 'approve')}>{busy === `approve:${user.id}` ? 'Approving…' : 'Approve'}</Button><Button kind="ghost" disabled={busy !== ''} onClick={() => void userAction(user, 'deny')}>Deny</Button></>}
        {user.status !== 'pending' && user.id !== selfId && <Button kind="secondary" disabled={busy !== ''} onClick={() => void userAction(user, 'toggle')}>{user.status === 'active' ? 'Disable' : 'Enable'}</Button>}
        {user.status === 'active' && user.verified && !user.roles.includes('administrator') && <Button kind="ghost" disabled={busy !== ''} onClick={event => openPromotion(user, event.currentTarget)}>Promote</Button>}
      </td></tr>)}</tbody></table></div><div className="pagination-row"><Button kind="ghost" disabled={pageInfo.page <= 1} onClick={() => { const nextPage = pageInfo.page - 1; setPage(nextPage); void load(nextPage); }}>Previous</Button><span>Page {pageInfo.page} of {pageInfo.pages} · {countLabel(pageInfo.total, 'account')}</span><Button kind="ghost" disabled={pageInfo.page >= pageInfo.pages} onClick={() => { const nextPage = pageInfo.page + 1; setPage(nextPage); void load(nextPage); }}>Next</Button></div></>}
    </section>
    <section className="panel"><div className="panel-heading"><div><div className="eyebrow">INVITATIONS</div><h2>Recent invitations</h2></div><Button kind="secondary" disabled={loading} onClick={() => void load(page)}>Refresh</Button></div>{invitations.length === 0 ? <Empty title="No invitations" detail="New and recent invitation links will appear here." /> : <div className="table-wrap"><table><thead><tr><th>Email</th><th>Role</th><th>Created</th><th>Expires</th><th>Status</th><th><span className="visually-hidden">Actions</span></th></tr></thead><tbody>{invitations.map(invitation => <tr key={invitation.id}><td>{invitation.email}</td><td>{sentence(invitation.role)}</td><td>{new Date(invitation.created_at).toLocaleDateString()}</td><td>{new Date(invitation.expires_at).toLocaleDateString()}</td><td>{invitation.accepted ? <StatusPill status="accepted" /> : invitation.revoked ? <StatusPill status="revoked" /> : <StatusPill status="pending" />}</td><td>{!invitation.accepted && !invitation.revoked && <Button kind="ghost" disabled={busy !== ''} onClick={() => void revokeInvitation(invitation)}>Revoke</Button>}</td></tr>)}</tbody></table></div>}</section>
    {promotionTarget && <div className="confirmation-backdrop"><section ref={promotionDialog} className="confirmation-dialog" tabIndex={-1} role="dialog" aria-modal="true" aria-labelledby="promotion-dialog-title" aria-describedby="promotion-dialog-description" onClick={event => event.stopPropagation()}>
      <div className="eyebrow">TEAM ACCESS</div><h2 id="promotion-dialog-title">Make administrator</h2>
      <p id="promotion-dialog-description"><b>{promotionTarget.email}</b> will be able to manage users, invitations, and application-wide audit records. Their current sessions will end, and they must sign in again.</p>
      {!promotionTarget.verified || promotionTarget.status !== 'active' || promotionTarget.roles.includes('administrator') ? <Notice tone="danger">This account no longer meets the requirements for administrator promotion.</Notice> : null}
      <div id="promotion-dialog-feedback" ref={promotionFeedback} tabIndex={promotionError ? -1 : undefined}><ErrorText error={promotionError} /></div>
      <div className="confirmation-actions"><button ref={promotionCancel} className="button button-secondary" type="button" disabled={Boolean(busy)} onClick={closePromotion}>Cancel</button><button className="button button-primary" type="button" disabled={Boolean(busy) || !promotionRetryAllowed || !promotionTarget.verified || promotionTarget.status !== 'active' || promotionTarget.roles.includes('administrator')} onClick={() => void promoteTarget()}>{busy === `promote:${promotionTarget.id}` ? 'Making administrator…' : 'Make administrator'}</button></div>
    </section></div>}
  </>;
}

function AuditIdentifier({ value }: { value: string }) {
  const parts = value.split(/(?<=[.@_])/);
  return <>{parts.map((part, index) =>
    <React.Fragment key={index}>{index > 0 && <wbr />}{part}</React.Fragment>,
  )}</>;
}

function AuditPage() {
  const [searchParams, setSearchParams] = useSearchParams();
  const searchString = searchParams.toString();
  const appliedEventType = (searchParams.get('event_type') || '').trim().slice(0, 100);
  const appliedOutcome = (searchParams.get('outcome') || '').trim().slice(0, 40);
  const showRoutine = searchParams.get('routine') === '1';
  const rawPage = searchParams.get('page');
  const parsedPage = rawPage === null ? 1 : Number(rawPage);
  const requestedPage = rawPage !== null && /^\d+$/.test(rawPage) && Number.isSafeInteger(parsedPage) && parsedPage >= 1 ? parsedPage : 1;
  const [items, setItems] = useState<any[]>([]);
  const [filter, setFilter] = useState(appliedEventType);
  const [outcome, setOutcome] = useState(appliedOutcome);
  const [pageInfo, setPageInfo] = useState({ page: 1, pages: 1, total: 0 });
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const detailsHeading = useRef<HTMLHeadingElement>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<unknown>(null);
  const [refreshVersion, setRefreshVersion] = useState(0);
  useEffect(() => { setFilter(appliedEventType); setOutcome(appliedOutcome); }, [appliedEventType, appliedOutcome]);
  useEffect(() => {
    let current = true;
    setLoading(true); setError(null);
    void api<any>(`/admin/audit?event_type=${encodeURIComponent(appliedEventType)}&outcome=${encodeURIComponent(appliedOutcome)}&page=${requestedPage}${showRoutine ? '&include_routine=true' : ''}`)
      .then(result => {
        if (!current) return;
        setItems(result.items); setPageInfo({ page: result.page, pages: result.pages, total: result.total });
        setSelectedId(selected => result.items.some((item: any) => item.id === selected) ? selected : null);
        const params = new URLSearchParams(searchString);
        const normalizedEventType = String(result.event_type || '');
        const normalizedOutcome = String(result.outcome || '');
        if (normalizedEventType) params.set('event_type', normalizedEventType); else params.delete('event_type');
        if (normalizedOutcome) params.set('outcome', normalizedOutcome); else params.delete('outcome');
        const pageNeedsNormalization = rawPage !== null && (!/^\d+$/.test(rawPage) || !Number.isSafeInteger(parsedPage) || parsedPage !== requestedPage);
        if (result.page !== requestedPage || pageNeedsNormalization) params.set('page', String(result.page));
        if (params.toString() !== searchString) setSearchParams(params, { replace: true });
      })
      .catch(error => { if (current) setError(error); })
      .finally(() => { if (current) setLoading(false); });
    return () => { current = false; };
  }, [appliedEventType, appliedOutcome, showRoutine, requestedPage, rawPage, parsedPage, searchString, setSearchParams, refreshVersion]);
  useEffect(() => {
    const heading = detailsHeading.current;
    if (!heading) return;
    heading.focus({ preventScroll: true });
    heading.scrollIntoView({ block: 'nearest' });
  }, [selectedId]);
  function applyFilter() {
    setSelectedId(null);
    const params = new URLSearchParams(searchString);
    const eventType = filter.trim().slice(0, 100);
    const selectedOutcome = outcome.trim().slice(0, 40);
    if (eventType) params.set('event_type', eventType); else params.delete('event_type');
    if (selectedOutcome) params.set('outcome', selectedOutcome); else params.delete('outcome');
    params.delete('page');
    if (params.toString() === searchString) {
      setRefreshVersion(current => current + 1);
    } else {
      setSearchParams(params);
    }
  }
  function toggleRoutine(show: boolean) {
    const params = new URLSearchParams(searchString);
    if (show) params.set('routine', '1'); else params.delete('routine');
    params.delete('page');
    setSearchParams(params);
  }
  function showPage(page: number) {
    const params = new URLSearchParams(searchString);
    params.set('page', String(page));
    setSearchParams(params);
  }
  return <>
    <PageTitle eyebrow="ADMINISTRATION" title="Audit log" description="Filter, page through, and inspect security and data-operation events." />
    <ErrorText error={error} />
    <section className="panel"><div className="panel-heading"><div><div className="eyebrow">EVENT HISTORY</div><h2>Recent activity {!loading && !error && <span className="count-badge">{pageInfo.total}</span>}</h2></div><div className="filter-row"><TextInput aria-label="Event type or reference" placeholder="Event type or reference" value={filter} onChange={event => setFilter(event.target.value)} onKeyDown={event => event.key === 'Enter' && applyFilter()} /><SelectInput aria-label="Event outcome" value={outcome} onChange={event => setOutcome(event.target.value)}><option value="">All outcomes</option>{!['success', 'failure', 'denied', 'blocked'].includes(outcome) && outcome && <option value={outcome}>{statusLabel(outcome)}</option>}<option value="success">Success</option><option value="failure">Failure</option><option value="denied">Denied</option><option value="blocked">Blocked</option></SelectInput><Button kind="secondary" onClick={applyFilter}>Filter</Button></div></div>
      {!appliedEventType && <label className="routine-events"><input type="checkbox" checked={showRoutine} onChange={event => toggleRoutine(event.target.checked)} />Show routine events (saved credentials used, sessions renewed)</label>}
      {loading ? <LoadingState /> : error ? null : items.length === 0 ? <Empty title="No matching events" detail="Try a broader event type or outcome filter." /> : <>
        <div className="table-wrap"><table className="audit-table">
          <thead><tr><th>Event</th><th>Outcome</th><th>Actor</th><th>Target</th><th>Time</th><th>Reference</th><th scope="col">Actions</th></tr></thead>
          <tbody>{items.map(item => {
            const expanded = selectedId === item.id;
            const detailsId = `audit-details-${item.id}`;
            return <React.Fragment key={item.id}>
              <tr className={expanded ? 'row-selected' : ''}>
                <td><b><AuditIdentifier value={item.event_type} /></b></td>
                <td><StatusPill status={item.outcome || 'recorded'} /></td>
                <td><AuditIdentifier value={item.actor || 'System'} /></td>
                <td><AuditIdentifier value={item.target || '—'} /></td>
                <td><Time value={item.occurred_at} /></td>
                <td className="mono">{item.request_id || '—'}</td>
                <td><Button kind="ghost" aria-expanded={expanded} aria-controls={expanded ? detailsId : undefined}
                  onClick={() => setSelectedId(expanded ? null : item.id)}>{expanded ? 'Close details' : 'Details'}</Button></td>
              </tr>
              {expanded && <tr className="audit-detail-row"><td colSpan={7}>
                <section id={detailsId} className="audit-detail">
                  <h3 tabIndex={-1} ref={detailsHeading}>Event details</h3>
                  <dl>
                    <dt>Exact time</dt><dd>{new Date(item.occurred_at).toLocaleString()}</dd>
                    <dt>Event ID</dt><dd className="mono">{item.id}</dd>
                    <dt>Request reference</dt><dd className="mono">{item.request_id || '—'}</dd>
                    <dt>Recorded details</dt><dd><pre tabIndex={0} aria-label="Recorded details">{JSON.stringify(item.detail || {}, null, 2)}</pre></dd>
                  </dl>
                </section>
              </td></tr>}
            </React.Fragment>;
          })}</tbody>
        </table></div>
        <div className="pagination-row">
          <Button kind="ghost" disabled={pageInfo.page <= 1} onClick={() => showPage(pageInfo.page - 1)}>Previous</Button>
          <span>Page {pageInfo.page} of {pageInfo.pages} · {countLabel(pageInfo.total, 'event')}</span>
          <Button kind="ghost" disabled={pageInfo.page >= pageInfo.pages} onClick={() => showPage(pageInfo.page + 1)}>Next</Button>
        </div>
      </>}
    </section>
  </>;
}

function unselectedMatrixCase(item: { status: string; code?: string }) {
  return item.status === 'skipped' && item.code === 'matrix_case_unselected';
}

function DiagnosticsPage() {
  const confirm = useConfirm();
  const [state, setState] = useState<any>(null);
  const [catalog, setCatalog] = useState<any>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<unknown>(null);
  const [notice, setNotice] = useState('');
  const [busy, setBusy] = useState('');
  const [searchParams, setSearchParams] = useSearchParams();
  const runSubmissionKey = useRef('');
  const scratchSubmissionKeys = useRef<Record<string, string>>({});
  const matrixSubmission = useRef<{ signature: string; key: string } | null>(null);
  const loadOrder = useRef(0);
  const lastAppliedLoad = useRef(0);
  const currentQuery = useRef('');
  const resultHeading = useRef<HTMLHeadingElement>(null);
  const planHeading = useRef<HTMLHeadingElement>(null);
  const requestedRunId = searchParams.get('run_id');
  const requestedPlanId = searchParams.get('matrix_plan_id');
  const selectedRun = state?.selected_run?.id === requestedRunId ? state.selected_run : null;
  const active = Boolean(state?.active_run_id);
  const approvals = state?.approvals || [];
  const [approvalId, setApprovalId] = useState('');
  const [selection, setSelection] = useState('fanout');
  const [reference, setReference] = useState('postgres');
  const [caseScope, setCaseScope] = useState('all');
  const [caseIds, setCaseIds] = useState<string[]>([]);
  const [startupConsent, setStartupConsent] = useState(false);
  const [provisions, setProvisions] = useState<string[]>([]);
  const [reportAttempt, setReportAttempt] = useState(0);
  const [reportFailed, setReportFailed] = useState(false);
  const [supportReport, setSupportReport] = useState('');
  const query = new URLSearchParams();
  for (const key of ['run_id', 'preview_id', 'matrix_plan_id']) {
    const value = searchParams.get(key);
    if (value) query.set(key, value);
  }
  const queryKey = query.toString();
  const visibleCases = (catalog?.cases || []).filter((item: any) =>
    selection === 'full' || (selection === 'fanout' && item.fanout) || (selection === 'remote' && item.remote_references.includes(reference)),
  );
  const plan = state?.matrix_plan?.id === requestedPlanId ? state.matrix_plan : null;
  const scratchPreview = state?.preview;
  const matrixCases = plan?.manifest.cases || [];
  const unselectedPlanCases = matrixCases.filter(unselectedMatrixCase);
  const skippedRunCases = (selectedRun?.checks || []).filter(unselectedMatrixCase);
  const selectedChecks = (selectedRun?.checks || []).filter(
    (item: { status: string; code?: string }) => !unselectedMatrixCase(item),
  );
  const planExpired = plan?.status === 'previewed' && new Date(plan.expires_at) <= new Date();
  async function load() {
    const request = ++loadOrder.current;
    const canApply = () => queryKey === currentQuery.current && request > lastAppliedLoad.current;
    try {
      const result = await api<any>(`/admin/diagnostics${queryKey ? `?${queryKey}` : ''}`);
      if (canApply()) {
        lastAppliedLoad.current = request;
        setState(result);
        setLoading(false);
      }
    }
    catch (e) {
      if (canApply()) {
        lastAppliedLoad.current = request;
        setError(e);
        setLoading(false);
      }
    }
  }
  useEffect(() => {
    currentQuery.current = queryKey;
    void load();
  }, [queryKey]);
  useEffect(() => { void api<any>('/admin/diagnostics/catalog').then(setCatalog).catch(setError); }, []);
  useEffect(() => {
    if (selectedRun?.id) focusHeading(resultHeading.current);
  }, [selectedRun?.id]);
  useEffect(() => {
    if (plan?.id && !requestedRunId) focusHeading(planHeading.current);
  }, [plan?.id, requestedRunId]);
  useEffect(() => {
    if (!active) return;
    const timer = window.setInterval(() => void load(), 3000);
    return () => window.clearInterval(timer);
  }, [state?.active_run_id, queryKey]);
  useEffect(() => {
    setReportFailed(false);
    setSupportReport('');
    if (!selectedRun || ['queued', 'running', 'waiting_child', 'cancelling'].includes(selectedRun.status)) {
      return;
    }
    let current = true;
    void fetch(`${apiBasePath()}/admin/diagnostics/runs/${encodeURIComponent(selectedRun.id)}/report`, { credentials: 'same-origin', cache: 'no-store' })
      .then(async response => {
        if (!response.ok) throw new Error('Support report is unavailable.');
        return response.text();
      })
      .then(text => { if (current) setSupportReport(text); })
      .catch(() => { if (current) setReportFailed(true); });
    return () => { current = false; };
  }, [selectedRun?.id, selectedRun?.status, reportAttempt]);
  function updateLocation(values: Record<string, string>) {
    const params = new URLSearchParams(searchParams);
    for (const [key, value] of Object.entries(values)) {
      if (value) params.set(key, value);
      else params.delete(key);
    }
    setSearchParams(params, { replace: true });
  }
  async function start() {
    setBusy('readiness'); setError(null); setNotice('');
    try {
      if (!runSubmissionKey.current) runSubmissionKey.current = crypto.randomUUID().replaceAll('-', '');
      const result = await post<{ run: any; replayed: boolean }>('/admin/diagnostics', { submission_key: runSubmissionKey.current });
      runSubmissionKey.current = '';
      setNotice(result.replayed ? 'Opened the check that was already started.' : 'Check started.');
      updateLocation({ run_id: result.run.id });
    } catch (e) { setError(e); } finally { setBusy(''); }
  }
  async function cancel(id: string) {
    setBusy(`cancel:${id}`); setError(null);
    try { await post(`/admin/diagnostics/${encodeURIComponent(id)}/cancel`, {}); setNotice('Cancellation requested. The final result will appear here.'); await load(); }
    catch (e) { setError(e); } finally { setBusy(''); }
  }
  async function createScratchPreview() {
    if (!approvalId) return;
    setBusy('scratch-preview'); setError(null); setNotice('');
    const key = scratchSubmissionKeys.current[approvalId] || (scratchSubmissionKeys.current[approvalId] = crypto.randomUUID());
    try {
      const preview = await post<any>('/admin/diagnostics/scratch/previews', { approval_id: approvalId, submission_key: key });
      delete scratchSubmissionKeys.current[approvalId];
      updateLocation({ preview_id: preview.id });
      setNotice('Preview created. No data was written and no compute was started.');
    } catch (e) { setError(e); } finally { setBusy(''); }
  }
  async function acceptScratchPreview() {
    if (!scratchPreview) return;
    setBusy('scratch-accept'); setError(null);
    try { await post(`/admin/diagnostics/scratch/previews/${encodeURIComponent(scratchPreview.id)}/accept`, {}); setNotice('Preview accepted. No data was written and no transfer was started.'); await load(); }
    catch (e) { setError(e); } finally { setBusy(''); }
  }
  async function runScratchPreview() {
    if (!scratchPreview) return;
    setBusy('scratch-run'); setError(null);
    try {
      const result = await post<any>(`/admin/diagnostics/scratch/previews/${encodeURIComponent(scratchPreview.id)}/run`, {});
      setNotice(result.replayed ? 'Opened the test transfer that was already started.' : 'Test transfer from CSV to PostgreSQL started.');
      updateLocation({ run_id: result.run.id });
    } catch (e) { setError(e); } finally { setBusy(''); }
  }
  async function createMatrixPreview(event: React.FormEvent) {
    event.preventDefault(); setBusy('matrix-preview'); setError(null); setNotice('');
    const body = { selection, reference: selection === 'remote' ? reference : '', case_scope: caseScope, case_ids: caseScope === 'subset' ? caseIds : [], startup: startupConsent, provision: provisions };
    const signature = JSON.stringify(body);
    if (!matrixSubmission.current || matrixSubmission.current.signature !== signature) matrixSubmission.current = { signature, key: crypto.randomUUID() };
    try {
      const result = await post<any>('/admin/diagnostics/matrix/previews', { ...body, submission_key: matrixSubmission.current.key });
      matrixSubmission.current = null;
      updateLocation({ matrix_plan_id: result.id });
      setNotice('Test plan saved. Nothing is checked or written until you start it.');
    } catch (e) { setError(e); } finally { setBusy(''); }
  }
  async function acceptMatrixPlan() {
    if (!plan) return;
    setBusy('matrix-accept'); setError(null);
    try { await post(`/admin/diagnostics/matrix/plans/${encodeURIComponent(plan.id)}/accept`, {}); setNotice('Test plan accepted. No data was written and no compute was started.'); await load(); }
    catch (e) { setError(e); } finally { setBusy(''); }
  }
  async function runMatrixPlan() {
    if (!plan) return;
    setBusy('matrix-run'); setError(null);
    try {
      const result = await post<any>(`/admin/diagnostics/matrix/plans/${encodeURIComponent(plan.id)}/run`, {});
      setNotice(result.replayed ? 'Opened the test plan run that was already started.' : 'Test plan started.');
      updateLocation({ run_id: result.run.id });
    } catch (e) { setError(e); } finally { setBusy(''); }
  }
  async function resolveResource(resource: any) {
    if (!await confirm({ title: 'Release the hold on this target?', message: 'Continue only if you checked this exact target in the provider, and either finished the cleanup or confirmed that it does not exist.', action: 'Release hold', danger: true })) return;
    setBusy(`resolve:${resource.id}`); setError(null);
    try { await post(`/admin/diagnostics/resources/${encodeURIComponent(resource.id)}/resolve`, { confirm_reconciliation: true }); setNotice('Hold released.'); await load(); }
    catch (e) { setError(e); } finally { setBusy(''); }
  }
  async function cleanupResource(resource: any) {
    if (!await confirm({ title: 'Retry the PostgreSQL cleanup?', message: 'Data Mover removes the test table only if it is still the one this check created.', action: 'Retry cleanup' })) return;
    setBusy(`cleanup:${resource.id}`); setError(null);
    try { await post(`/admin/diagnostics/resources/${encodeURIComponent(resource.id)}/cleanup`, {}); setNotice('PostgreSQL cleanup finished.'); await load(); }
    catch (e) { setError(e); } finally { setBusy(''); }
  }
  async function copyReport() {
    try { await navigator.clipboard.writeText(supportReport); setNotice('Support report copied.'); }
    catch { setError(new ApiError('Clipboard access is unavailable. Select and copy the report text manually.', 0)); }
  }
  function openRun(runId: string) {
    if (selectedRun?.id === runId) focusHeading(resultHeading.current);
    else updateLocation({ run_id: runId });
  }
  function toggleCase(key: string) { setCaseIds(current => current.includes(key) ? current.filter(item => item !== key) : [...current, key]); }
  function toggleProvision(provider: string) { setProvisions(current => current.includes(provider) ? current.filter(item => item !== provider) : [...current, provider]); }
  return <>
    <PageTitle eyebrow="ADMINISTRATION" title="Live diagnostics" description="Test your providers and routes with sample data, and look back at past checks." actions={<div className="readiness-launch"><p id="readiness-cost-warning" className="readiness-cost-warning" role="note">A stopped Databricks cluster or SQL warehouse can start and incur charges when the saved connection allows startup.</p><Button aria-describedby="readiness-cost-warning" disabled={Boolean(busy) || active || state?.deployment_busy} onClick={() => void start()}>{busy === 'readiness' ? 'Submitting…' : active ? 'Check running' : state?.deployment_busy ? 'Another check is running' : 'Start readiness check'}</Button></div>} />
    <ErrorText error={error} />{notice && <Notice tone="success">{notice}</Notice>}
    {state?.deployment_busy && <Notice tone="info">Another administrator is running a check. You can start one when it finishes.</Notice>}
    {loading ? <LoadingState /> : <>
      <section className="panel"><div className="panel-heading"><div><div className="eyebrow">PAST CHECKS</div><h2>Recent checks</h2></div><Button kind="secondary" onClick={() => {
        if (reportFailed) setReportAttempt(attempt => attempt + 1);
        void load();
      }}>Refresh</Button></div>
        {(state?.items || []).length === 0 ? <Empty title="No checks yet" detail="Start a readiness check, or preview a test transfer below." /> : <div className="table-wrap"><table><thead><tr><th>Check</th><th>Status</th><th>Mode</th><th>Started</th><th>Finished</th><th>Steps</th><th><span className="visually-hidden">Actions</span></th></tr></thead><tbody>{state.items.map((item: any) => <tr key={item.id} className={selectedRun?.id === item.id ? 'row-selected' : ''}><td><button className="table-primary" onClick={() => openRun(item.id)}>{item.suite_version}</button><small className="subcell mono">{item.id}</small></td><td><StatusPill status={item.status} /></td><td>{sentence(item.mode)}</td><td className="nowrap"><Time value={item.started_at || item.created_at} /></td><td className="nowrap">{item.finished_at ? <Time value={item.finished_at} /> : '—'}</td><td>{item.checks.length}</td><td>{['queued', 'running', 'waiting_child', 'cancelling'].includes(item.status) && <Button kind="secondary" disabled={Boolean(busy)} onClick={() => void cancel(item.id)}>{busy === `cancel:${item.id}` ? 'Requesting…' : 'Cancel'}</Button>}</td></tr>)}</tbody></table></div>}
      </section>

      {selectedRun && <>
        <section className="panel"><div className="panel-heading"><div><div className="eyebrow">CHECK RESULTS</div><h2 tabIndex={-1} ref={resultHeading} className="panel-focus-heading">Check {selectedRun.id.slice(0, 8)} · {selectedRun.suite_version}</h2><small className="mono">{selectedRun.id} · {selectedRun.mode} mode</small></div><StatusPill status={selectedRun.status} /></div>
          <div className="diagnostic-check-list">{selectedChecks.length ? selectedChecks.map((check: any, index: number) => <div className="diagnostic-check" key={check.key || index}><StatusPill status={check.status || 'pending'} /><div><b>{check.label || check.key || `Check ${index + 1}`}</b><small className="mono">{check.code || '—'}</small></div></div>) : <p className="muted">Results appear here as each step finishes.</p>}</div>
          {skippedRunCases.length > 0 && <details className="diagnostic-skipped">
            <summary>{countLabel(skippedRunCases.length, 'case')} not part of this check</summary>
            <ul>{skippedRunCases.map((check: any) => <li key={check.key}>{catalog?.cases.find((item: any) => item.key === check.key)?.label || check.label}</li>)}</ul>
          </details>}
          {!!state.child_runs?.length && <section className="run-evidence">
            <h3>Test transfers</h3>
            {state.child_runs.map((child: any) => <div className="diagnostic-check" key={child.id}>
              <StatusPill status={child.status} />
              <div>
                <Link to={`/pipeline?run_id=${encodeURIComponent(child.id)}`}>Open transfer {child.id.slice(0, 8)}</Link>
                <small>Stage: {sentence(child.stage)} · Destination: {impactLabels[child.impact] || sentence(child.impact)} · Verification: {sentence(child.verification)}</small>
                {child.readback && <small>{child.readback}</small>}
              </div>
            </div>)}
          </section>}
          {['queued', 'running', 'waiting_child', 'cancelling'].includes(selectedRun.status) ? <p className="muted">This check is still running. The page updates by itself.</p> : <div className="support-report"><h3>Support report</h3><p className="muted">The report leaves out provider locations and detailed logs. Share it through your approved support channel.</p><div className="run-actions"><Button kind="secondary" disabled={!supportReport} onClick={() => void copyReport()}>Copy report</Button><a className="button button-secondary" href={`${apiBasePath()}/admin/diagnostics/runs/${encodeURIComponent(selectedRun.id)}/report`}>Download report</a></div>{reportFailed ? <Notice tone="danger">The report could not be loaded. <Button kind="secondary" onClick={() => setReportAttempt(attempt => attempt + 1)}>Retry report</Button></Notice> : <textarea className="report-preview" aria-label="Sanitized support report preview" readOnly rows={12} value={supportReport || 'Loading report…'} />}</div>}
        </section>
        {state.resources?.length > 0 && <section className="panel"><div className="panel-heading"><div><div className="eyebrow">DESTINATION REVIEW</div><h2>Test tables and files to check</h2></div></div><p className="muted">Look at each one in the provider. A target stays on hold until its cleanup is finished or you confirm that it does not exist.</p>{state.resources.map((resource: any) => <div className="diagnostic-plan-case" key={resource.id}><div><StatusPill status={resource.state} /><b>{resource.check_key.replaceAll('.', ' ')}</b><small>{resource.provider} · {resource.resource_kind} · cleanup {resource.cleanup_status.replaceAll('_', ' ')}</small><small className="mono">{resource.target_label}</small><div className="run-actions">{resource.can_cleanup && <Button kind="secondary" disabled={Boolean(busy) || state.active_run_id} onClick={() => void cleanupResource(resource)}>{busy === `cleanup:${resource.id}` ? 'Cleaning…' : 'Retry PostgreSQL cleanup'}</Button>}{resource.can_resolve && <Button kind="secondary" disabled={Boolean(busy) || state.active_run_id} onClick={() => void resolveResource(resource)}>{busy === `resolve:${resource.id}` ? 'Recording…' : 'Release hold'}</Button>}</div></div></div>)}</section>}
      </>}

      <section className="panel"><div className="panel-heading"><div><div className="eyebrow">TEST TRANSFER</div><h2>Try one transfer with sample data</h2></div>{scratchPreview && <StatusPill status={scratchPreview.status} />}</div>
        <p className="muted">A preview checks an approved target without writing data or starting compute. Accept the preview first, then start the transfer.</p>
        {approvals.length ? <div className="diagnostic-planner-row"><Field label="Approved destination"><SelectInput value={approvalId} onChange={event => setApprovalId(event.target.value)}><option value="">Choose an approval</option>{approvals.map((item: any) => <option key={item.approval_id} value={item.approval_id}>{item.approval_id} · {item.provider} · {item.cleanup} cleanup</option>)}</SelectInput></Field><Button kind="secondary" disabled={Boolean(busy) || !approvalId} onClick={() => void createScratchPreview()}>{busy === 'scratch-preview' ? 'Checking target…' : 'Create preview'}</Button></div> : <Notice tone="info">No test targets are approved yet. An operator must add them with the DIAGNOSTIC_SCRATCH_APPROVALS setting.</Notice>}
        {scratchPreview && <div className="diagnostic-review"><div className="diagnostic-summary-grid"><div><small>Source</small><b>{scratchPreview.source_label}</b></div><div><small>Approved target</small><b className="mono">{scratchPreview.target_label}</b></div><div><small>Transfer limit</small><b>{countLabel(scratchPreview.rows_limit, 'row')} · {scratchPreview.bytes_limit.toLocaleString()} bytes</b></div><div><small>Cleanup</small><b>{scratchPreview.cleanup}</b></div><div><small>Compute</small><b>{scratchPreview.compute_label}</b></div><div><small>Expires</small><b>{formatTime(scratchPreview.expires_at)}</b></div></div>
          {scratchPreview.expected_rows && <p>The sample has {countLabel(scratchPreview.expected_rows, 'row')}. The check compares every value after the transfer.</p>}
          <div className="diagnostic-check-list">{scratchPreview.checks.map((check: any) => <div className="diagnostic-check" key={check.name}><StatusPill status={check.status} /><div><b>{sentence(check.name)}</b>{check.code && <small className="mono">{check.code}</small>}</div></div>)}</div>
          {scratchPreview.accepted_run_id && <Button kind="secondary" onClick={() => openRun(scratchPreview.accepted_run_id)}>Open test transfer</Button>}
          {scratchPreview.can_accept && <Button disabled={Boolean(busy)} onClick={() => void acceptScratchPreview()}>{busy === 'scratch-accept' ? 'Accepting…' : 'Accept preview'}</Button>}
      {scratchPreview.can_run && <Button disabled={Boolean(busy) || active || state?.deployment_busy} onClick={() => void runScratchPreview()}>{busy === 'scratch-run' ? 'Launching…' : 'Run CSV to PostgreSQL test transfer'}</Button>}
          {scratchPreview.status === 'blocked' && <Notice tone="danger">This preview can’t be accepted because a check on the target or connection failed. Fix the problem, then create a new preview.</Notice>}
        </div>}
      </section>

      <section className="panel"><div className="panel-heading"><div><div className="eyebrow">ROUTE TESTS</div><h2>Test routes and write modes with sample data</h2></div>{plan && <StatusPill status={plan.status} />}</div>
        <p className="muted">A saved test plan lists the routes to test and where each one writes. Saving and accepting a plan does not write data. Targets are checked when you start it.</p>
        <form className="form-stack diagnostic-matrix-form" onSubmit={event => void createMatrixPreview(event)}>
          <div className="diagnostic-planner-row"><Field label="Coverage"><SelectInput value={selection} onChange={event => { setSelection(event.target.value); setCaseIds([]); }}><option value="fanout">CSV fan-out</option><option value="remote">Remote source verification</option><option value="full">Full route and write mode coverage</option></SelectInput></Field>{selection === 'remote' && <Field label="Reference destination"><SelectInput value={reference} onChange={event => setReference(event.target.value)}>{(catalog?.destinations || []).map((item: any) => <option key={item.value} value={item.value}>{item.label}</option>)}</SelectInput></Field>}<Field label="Case scope"><SelectInput value={caseScope} onChange={event => setCaseScope(event.target.value)}><option value="all">All compatible cases</option><option value="subset">Only checked cases</option></SelectInput></Field></div>
          {caseScope === 'subset' && <div className="diagnostic-case-grid">{visibleCases.map((item: any) => <label className="diagnostic-case-option" key={item.key}><input type="checkbox" checked={caseIds.includes(item.key)} onChange={() => toggleCase(item.key)} /><span><b>{item.label}</b><small>{item.source} → {item.destination} · {item.mode}</small></span></label>)}</div>}
          <label className="consent-row"><input type="checkbox" checked={startupConsent} onChange={event => setStartupConsent(event.target.checked)} />Allow this plan to start approved Databricks compute if it is stopped. This can incur charges.</label>
          <fieldset className="diagnostic-provisions"><legend>Optional Foundry dataset creation</legend>{(catalog?.provisions || []).map((item: any) => <label key={item.value}><input type="checkbox" checked={provisions.includes(item.value)} onChange={() => toggleProvision(item.value)} />Create scratch {item.label} dataset (manual cleanup).</label>)}</fieldset>
          <div className="form-actions"><Button kind="secondary" disabled={Boolean(busy) || (caseScope === 'subset' && caseIds.length === 0)}>{busy === 'matrix-preview' ? 'Creating plan…' : 'Save test plan'}</Button></div>
        </form>
        {plan && <div className="diagnostic-review">
          <h3 ref={planHeading} tabIndex={-1} className="panel-focus-heading">Review test plan</h3>
          <div className="diagnostic-summary-grid"><div><small>Coverage</small><b>{plan.manifest.selection}{plan.manifest.reference ? ` · ${plan.manifest.reference}` : ''}</b></div><div><small>Execution mode</small><b>{plan.manifest.mode}</b></div><div><small>Databricks startup consent</small><b>{plan.manifest.startup ? 'Granted for this plan' : 'Not granted'}</b></div><div><small>Expires</small><b>{formatTime(plan.expires_at)}</b></div></div>
          <p className="muted">{countLabel(plan.case_previews.length, 'target')} in this plan. Connections and targets are checked when you start it.</p>
          <div className="run-actions">{plan.status === 'previewed' && <Button kind="secondary" disabled={Boolean(busy) || planExpired} onClick={() => void acceptMatrixPlan()}>{busy === 'matrix-accept' ? 'Accepting…' : 'Accept test plan'}</Button>}{plan.status === 'accepted' && <Button disabled={Boolean(busy) || active || state?.deployment_busy} onClick={() => void runMatrixPlan()}>{busy === 'matrix-run' ? 'Launching…' : 'Start test plan'}</Button>}{plan.status === 'launched' && plan.accepted_run_id && <Button kind="secondary" onClick={() => openRun(plan.accepted_run_id)}>Open test results</Button>}</div>
          {planExpired && <Notice tone="danger">This plan expired. Save a new one before you accept it.</Notice>}
          {plan.case_previews.map((item: any) => <div className="diagnostic-plan-case" key={item.key}><div><StatusPill status={item.status} /><b>{item.label}</b><small>Source: {item.source_label}</small><small>Target: <span className="mono">{item.target_label}</span></small><small>{item.rows_limit} row limit · {item.bytes_limit.toLocaleString()} byte limit · {item.cleanup} cleanup</small></div></div>)}
          {matrixCases.filter((item: any) => item.status !== 'pending' && !unselectedMatrixCase(item)).map((item: any) => <div className="diagnostic-check" key={item.key}><StatusPill status={item.status} /><span>{catalog?.cases.find((item2: any) => item2.key === item.key)?.label || item.key} {item.code && <small className="mono">{item.code}</small>}</span></div>)}
          {(plan.manifest.provision || []).filter((item: any) => item.status !== 'skipped').map((item: any) => <div className="diagnostic-check" key={item.key}><StatusPill status={item.status} /><span>{item.key.replaceAll('.', ' ')}{item.binding ? ` · ${item.binding.name} · parent ${item.binding.parent_folder}` : item.code ? ` · ${item.code}` : ''}</span></div>)}
          {unselectedPlanCases.length > 0 && <details className="diagnostic-skipped">
            <summary>{countLabel(unselectedPlanCases.length, 'case')} not part of this plan</summary>
            <ul>{unselectedPlanCases.map((item: any) => <li key={item.key}>{catalog?.cases.find((entry: any) => entry.key === item.key)?.label || item.key}</li>)}</ul>
          </details>}
        </div>}
      </section>


    </>}
  </>;
}

function NotFound() { usePageTitle('Page not found'); return <main className="auth-layout"><div className="auth-brand"><BrandMark /><span>DATA MOVER</span></div><section className="auth-card"><div className="auth-kicker">404 · PAGE NOT FOUND</div><h1>This page doesn’t exist</h1><p className="muted">The link may be old or mistyped.</p><Link to="/pipeline" className="button button-primary">Return to pipelines</Link></section></main>; }

const pagePath = document.querySelector<HTMLMetaElement>('meta[name="app-page-path"]')?.content;
const { pathname, search, hash } = window.location;
if (pagePath && appMount && pathname !== appMount && !pathname.startsWith(appMount + '/')) {
  // A Workbench proxy can strip its alias before forwarding the request. Move
  // to the mount that owns the session cookies before the first API request.
  window.location.replace(appMount + pagePath + search + hash);
} else {
  createRoot(document.getElementById('root')!).render(<App />);
}
