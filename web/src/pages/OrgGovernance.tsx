import { useEffect, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { admin, org } from '../api/endpoints';
import { ApiError, errorMessage } from '../api/http';
import type { ConsoleOrg, OrgStatus } from '../api/types';
import { Badge, Dialog, ErrorBox, fmtTime, SkeletonList } from '../components/ui';
import { toast } from '../state/ui';

const STATUS: Record<OrgStatus, { label: string; tone: 'warn' | 'ok' | 'bad' }> = {
  PENDING: { label: 'Waiting for SBN to verify', tone: 'warn' }, ACTIVE: { label: 'Active', tone: 'ok' }, SUSPENDED: { label: 'Suspended', tone: 'bad' },
};
export function StatusBadge({ status }: { status: OrgStatus }) { return <Badge tone={STATUS[status].tone}>{STATUS[status].label}</Badge>; }

const issuesOf = (e: unknown): { path: string; message: string }[] =>
  e instanceof ApiError ? ((e.body as { error?: { details?: { issues?: { path: string; message: string }[] } } } | undefined)?.error?.details?.issues ?? []) : [];

// ------------------------------------------------------------------ the organization's own identity and limits
export function Limits({ orgId, editable }: { orgId?: string; editable: boolean }) {
  const qc = useQueryClient();
  const m = useQuery({ queryKey: ['org-mandate', orgId], queryFn: () => org.mandate(orgId) });
  const idn = useQuery({ queryKey: ['org-identity', orgId], queryFn: () => org.identity(orgId) });
  const [f, setF] = useState({ max: '', target: '', countries: '', margin: '' });
  const [who, setWho] = useState({ legal_name: '', signatory: '' });
  const [note, setNote] = useState('');
  const [issues, setIssues] = useState<{ path: string; message: string }[]>([]);
  useEffect(() => {
    const a = (m.data?.active ?? m.data?.defaults ?? {}) as Record<string, unknown>;
    setF({ max: String(a.max_price_pct_of_index ?? ''), target: String(a.target_price_pct_of_index ?? ''), countries: ((a.excluded_countries as string[] | undefined) ?? []).join(', '), margin: String(a.min_margin_pct ?? '') });
  }, [m.data]);
  useEffect(() => { if (idn.data) setWho({ legal_name: idn.data.legal_name ?? '', signatory: idn.data.signatory ?? '' }); }, [idn.data]);
  const saveId = useMutation({
    mutationFn: () => org.saveIdentity({ legal_name: who.legal_name.trim(), signatory: who.signatory.trim() }),
    onSuccess: () => { toast.ok('Saved. SBN checks it when it verifies your organization.'); void qc.invalidateQueries({ queryKey: ['org-identity', orgId] }); }, onError: (e) => toast.error(errorMessage(e)),
  });
  const buyer = m.data?.kind === 'BUYER';
  const save = useMutation({
    mutationFn: () => org.saveMandate(buyer
      ? { max_price_pct_of_index: Number(f.max), target_price_pct_of_index: Number(f.target), excluded_countries: f.countries.split(/[\s,]+/).map((c) => c.trim().toUpperCase()).filter(Boolean) }
      : { min_margin_pct: Number(f.margin) }, note),
    onSuccess: (r) => { toast.ok(`Signed as version ${r.version}. New projects use it; running ones keep the version they started with.`); setNote(''); setIssues([]); void qc.invalidateQueries({ queryKey: ['org-mandate', orgId] }); void qc.invalidateQueries({ queryKey: ['org', orgId] }); },
    onError: (e) => { const d = issuesOf(e); setIssues(d); toast.error(d.length ? 'Some limits are not allowed' : errorMessage(e)); },
  });
  if (m.isLoading || idn.isLoading) return <SkeletonList rows={4} />;
  if (m.isError || !m.data) return <ErrorBox error={m.error} onRetry={() => void m.refetch()} />;
  const v = m.data;
  return (
    <div className="stack">
      <div className="callout info"><span aria-hidden="true">i</span><div>These are <b>your organization&rsquo;s own limits</b>. Your agent works inside them and the platform enforces them in code. {v.visible ? 'Only your organization’s admin can read them: SBN and the other side never see the values.' : 'You are looking at this organization as SBN: you can see that limits were signed and when, never what they say.'} Each change is signed as a new version; projects keep the version they started with.</div></div>
      <section className="card pad stack">
        <div className="card-head"><h2>Who you are</h2>{idn.data && <StatusBadge status={idn.data.status} />}</div>
        {idn.data?.status_reason && <div className="callout bad" role="alert"><div>{idn.data.status_reason}</div></div>}
        <div className="row wrap">
          <div className="field grow"><label htmlFor="id-n">Registered legal name</label><input id="id-n" className="input" disabled={!editable} maxLength={200} value={who.legal_name} onChange={(e) => setWho({ ...who, legal_name: e.target.value })} /></div>
          <div className="field grow"><label htmlFor="id-s">Authorised signatory</label><input id="id-s" className="input" disabled={!editable} maxLength={200} value={who.signatory} onChange={(e) => setWho({ ...who, signatory: e.target.value })} /></div>
          {editable && <div className="field"><label>&nbsp;</label><button className="btn" disabled={saveId.isPending || who.legal_name.trim().length < 2 || who.signatory.trim().length < 2} onClick={() => saveId.mutate()}>Save</button></div>}
        </div>
        <p className="hint">Declared by you and not yet checked by anyone until SBN verifies it. SBN compares the name with the sanctions lists; a similar name is never cleared automatically.</p>
      </section>
      <section className="card pad stack">
        <div className="card-head"><h2>{buyer ? 'Your buying limits' : 'Your selling limits'}</h2>{v.active_version ? <Badge tone="accent">version {v.active_version}</Badge> : <Badge>not signed yet</Badge>}</div>
        {v.visible ? (
          <>
            {buyer ? (
              <div className="row wrap">
                <div className="field"><label htmlFor="lm-max">Highest price you will pay (% of market index)</label><input id="lm-max" className="input" type="number" min={50} max={300} disabled={!editable} value={f.max} onChange={(e) => setF({ ...f, max: e.target.value })} /></div>
                <div className="field"><label htmlFor="lm-t">Price you aim for (% of market index)</label><input id="lm-t" className="input" type="number" min={30} max={300} disabled={!editable} value={f.target} onChange={(e) => setF({ ...f, target: e.target.value })} /></div>
                <div className="field grow"><label htmlFor="lm-c">Countries you never buy from</label><input id="lm-c" className="input" placeholder="e.g. RU, KP" disabled={!editable} value={f.countries} onChange={(e) => setF({ ...f, countries: e.target.value })} /></div>
              </div>
            ) : (
              <div className="row wrap">
                <div className="field"><label htmlFor="lm-m">Lowest margin you accept (% above cost)</label><input id="lm-m" className="input" type="number" min={0} max={200} disabled={!editable} value={f.margin} onChange={(e) => setF({ ...f, margin: e.target.value })} /></div>
              </div>
            )}
            <p className="hint">{buyer ? '100 means the going market price for the category. Your agent never agrees above the highest price and aims for the target.' : 'Your agent never agrees to a price that leaves you less than this margin.'} {v.active ? '' : 'Until you sign limits, the platform uses its demo defaults for your side.'}</p>
            {issues.length > 0 && <div className="callout bad" role="alert"><div><b>Not saved:</b><ul className="reason-list">{issues.map((i, n) => <li key={n}>{i.message} <span className="code">{i.path}</span></li>)}</ul></div></div>}
            {editable && <div className="row wrap">
              <input className="input grow" aria-label="What changed" placeholder="What changed? (optional)" maxLength={300} value={note} onChange={(e) => setNote(e.target.value)} />
              <button className="btn primary" disabled={save.isPending} onClick={() => save.mutate()}>{save.isPending ? 'Signing…' : 'Sign as a new version'}</button></div>}
          </>
        ) : <p>{v.active_version ? `Version ${v.active_version} is signed and active.` : 'No limits have been signed yet.'}</p>}
      </section>
      <section className="card">
        <div className="card-head"><h2>Version history</h2></div>
        <table className="table"><thead><tr><th>Version</th><th>Signed</th><th>Note</th></tr></thead>
          <tbody>{v.versions.length === 0 ? <tr><td colSpan={3} className="muted">Nothing signed yet.</td></tr> : v.versions.map((x) => (
            <tr key={x.version}><td><b>v{x.version}</b> {x.version === v.active_version && <Badge tone="accent">active</Badge>}</td><td className="muted">{fmtTime(x.created_at)}</td><td>{x.note || <span className="muted">-</span>}</td></tr>))}</tbody></table>
      </section>
    </div>
  );
}

// ------------------------------------------------------------------ SBN console
type Act = { org: ConsoleOrg; kind: 'suspend' | 'reinstate' } | null;

export function SbnConsoleTab({ editable, onManage }: { editable: boolean; onManage: (id: string) => void }) {
  const qc = useQueryClient();
  const q = useQuery({ queryKey: ['console'], queryFn: admin.console, refetchInterval: 20_000 });
  const [act, setAct] = useState<Act>(null);
  const [reason, setReason] = useState('');
  const [th, setTh] = useState({ warn: '', review: '' });
  useEffect(() => { if (q.data) setTh({ warn: String(q.data.thresholds.warn_at), review: String(q.data.thresholds.review_at) }); }, [q.data]);
  const refresh = () => { void qc.invalidateQueries({ queryKey: ['console'] }); void qc.invalidateQueries({ queryKey: ['orgs'] }); };
  const verify = useMutation({ mutationFn: (id: string) => admin.verify(id), onSuccess: () => { toast.ok('Organization verified and active'); refresh(); }, onError: (e) => toast.error(errorMessage(e)) });
  const change = useMutation({
    mutationFn: () => (act!.kind === 'suspend' ? admin.suspend(act!.org.id, reason.trim()) : admin.reinstate(act!.org.id, reason.trim())),
    onSuccess: () => { toast.ok(act!.kind === 'suspend' ? 'Suspended' : 'Reinstated'); setAct(null); setReason(''); refresh(); }, onError: (e) => toast.error(errorMessage(e)),
  });
  const save = useMutation({
    mutationFn: () => admin.setThresholds({ warn_at: Number(th.warn), review_at: Number(th.review) }),
    onSuccess: () => { toast.ok('Saved'); refresh(); }, onError: (e) => toast.error(errorMessage(e)),
  });
  if (q.isLoading) return <SkeletonList rows={5} />;
  if (q.isError || !q.data) return <ErrorBox error={q.error} onRetry={() => void q.refetch()} />;
  const d = q.data;
  const orgs = d.organizations.items.filter((o) => !o.platform);
  const attention = orgs.filter((o) => d.needs_attention.includes(o.id));
  const n = (k: string) => d.organizations.by_status[k] ?? 0;
  return (
    <div className="stack">
      <section className="card pad">
        <div className="row wrap" style={{ gap: 24 }}>
          <div><div className="hint">Organizations</div><b>{orgs.length}</b> <span className="muted">({n('ACTIVE')} active, {n('PENDING')} waiting, {n('SUSPENDED')} suspended)</span></div>
          <div><div className="hint">Projects</div><b>{Object.values(d.projects).reduce((a, b) => a + b, 0)}</b> <span className="muted">({d.projects.RUNNING ?? 0} running)</span></div>
          <div><div className="hint">Agent mode</div><b>{d.llm_mode}</b></div>
          <div><div className="hint">Kill switch</div>{d.kill_switch ? <Badge tone="bad">on: no runs</Badge> : <Badge tone="ok">off</Badge>}</div>
        </div>
      </section>
      <section className="card">
        <div className="card-head"><h2>Needs your attention</h2><span className="hint">{attention.length}</span></div>
        {attention.length === 0 ? <p className="muted" style={{ padding: '10px 14px' }}>Nothing waiting: no organization is unverified or over the conduct review level.</p> : (
          <ul className="reason-list" style={{ padding: '6px 14px' }}>{attention.map((o) => (
            <li key={o.id}><b>{o.name}</b> {o.status === 'PENDING' ? 'is waiting to be verified.' : `has ${o.flags} flagged points (review level ${d.thresholds.review_at}). Look at the record, then decide; nothing is suspended automatically.`}</li>))}</ul>)}
      </section>
      <section className="card">
        <div className="card-head"><h2>Organizations</h2><span className="hint">conduct counts flagged negotiation turns; an inappropriate turn counts double</span></div>
        <table className="table"><thead><tr><th>Organization</th><th>Status</th><th>Declared identity</th><th>Limits</th><th>Conduct</th><th /></tr></thead>
          <tbody>{orgs.map((o) => (
            <tr key={o.id}>
              <td><b>{o.name}</b><div className="hint">{o.kind === 'BUYER' ? 'Buyer' : 'Supplier'} · {o.users} people · {o.projects} projects</div></td>
              <td><StatusBadge status={o.status} />{o.status_reason && <div className="hint">{o.status_reason}</div>}</td>
              <td>{o.legal_name ? <>{o.legal_name}<div className="hint">signatory {o.signatory}</div></> : <span className="muted">not declared</span>}</td>
              <td>{o.mandate_version ? `signed v${o.mandate_version}` : <span className="muted">platform defaults</span>}</td>
              <td><Badge tone={o.conduct === 'OK' ? 'ok' : o.conduct === 'WATCH' ? 'warn' : 'bad'}>{o.conduct === 'OK' ? 'fine' : o.conduct === 'WATCH' ? 'watch' : 'review'}</Badge> <span className="muted">{o.flags}</span></td>
              <td className="row" style={{ justifyContent: 'flex-end' }}>
                {editable && o.status === 'PENDING' && <button className="btn sm primary" disabled={verify.isPending} onClick={() => verify.mutate(o.id)}>Verify</button>}
                {editable && o.status !== 'SUSPENDED' && <button className="btn sm" onClick={() => { setReason(''); setAct({ org: o, kind: 'suspend' }); }}>Suspend</button>}
                {editable && o.status === 'SUSPENDED' && <button className="btn sm" onClick={() => { setReason(''); setAct({ org: o, kind: 'reinstate' }); }}>Reinstate</button>}
                <button className="btn sm" onClick={() => onManage(o.id)}>Open</button></td>
            </tr>))}</tbody></table>
      </section>
      {editable && (
        <form className="card pad stack" onSubmit={(e) => { e.preventDefault(); save.mutate(); }}>
          <h2>Conduct levels</h2>
          <div className="row wrap">
            <div className="field"><label htmlFor="th-w">Watch from</label><input id="th-w" className="input" type="number" min={1} value={th.warn} onChange={(e) => setTh({ ...th, warn: e.target.value })} /></div>
            <div className="field"><label htmlFor="th-r">Propose review from</label><input id="th-r" className="input" type="number" min={2} value={th.review} onChange={(e) => setTh({ ...th, review: e.target.value })} /></div>
            <div className="field"><label>&nbsp;</label><button className="btn" disabled={save.isPending}>Save levels</button></div>
          </div>
          <p className="hint">Points = flagged turns by the conduct check. Reaching a level only flags the organization for you; suspending is always your decision and needs a written reason.</p>
        </form>)}
      {act && (
        <Dialog title={`${act.kind === 'suspend' ? 'Suspend' : 'Reinstate'} ${act.org.name}`} onClose={() => setAct(null)}
          footer={<><button className="btn" onClick={() => setAct(null)}>Cancel</button><button className="btn primary" disabled={change.isPending || reason.trim().length < 10} onClick={() => change.mutate()}>{act.kind === 'suspend' ? 'Suspend' : 'Reinstate'}</button></>}>
          <div className="stack">
            <p>{act.kind === 'suspend' ? 'A suspended organization cannot start projects and its agents are not found, quoted or awarded. Running work is not touched. Its people can still sign in and read.' : 'The organization can act again from now on.'}</p>
            <div className="field"><label htmlFor="rs">Reason (recorded on the organization&rsquo;s audit chain)</label><textarea id="rs" className="textarea" maxLength={300} value={reason} onChange={(e) => setReason(e.target.value)} /></div>
          </div>
        </Dialog>)}
    </div>
  );
}
