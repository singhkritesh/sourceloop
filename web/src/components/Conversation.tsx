import { useQuery } from '@tanstack/react-query';
import { projects } from '../api/endpoints';
import { Badge, ErrorBox, SkeletonList } from './ui';
import type { SummaryThread } from '../api/summaryTypes';

const endTone = (code: string) => (code.startsWith('ACCEPTED') ? 'ok' : code.startsWith('ENDED') ? 'warn' : 'bad');
const VERDICT: Record<string, { label: string; tone: 'ok' | 'warn' | 'bad' | 'info' | 'accent' }> = {
  KEEP_TALKING: { label: 'still talking', tone: 'accent' }, CLOSE_TO_DEAL: { label: 'close to a deal', tone: 'ok' }, ABOVE_YOUR_LIMIT: { label: 'above your limit', tone: 'bad' },
  BELOW_YOUR_FLOOR: { label: 'below your floor', tone: 'bad' }, AGREED: { label: 'terms agreed', tone: 'ok' }, ENDED: { label: 'ended', tone: 'warn' },
};

/** Where this party stands, from its own point of view: how the other side is moving, how far its own limit is, where to stop. Built by code, not guessed. */
function Standing({ t }: { t: SummaryThread }) {
  if (!t.insights?.length) return null;
  const v = t.verdict ? VERDICT[t.verdict] : undefined;
  return (
    <div className="neg-standing" aria-label={`Where you stand with ${t.name}`}>
      <div className="row wrap"><b>Where you stand</b>{v && <Badge tone={v.tone}>{v.label}</Badge>}</div>
      <ul className="plain-list">{t.insights.map((i, k) => <li key={k} className={`ins ${i.kind}`}>{i.text}</li>)}</ul>
    </div>
  );
}

function Thread({ t, buyerSide }: { t: SummaryThread; buyerSide: boolean }) {
  return (
    <div className="neg-thread">
      <div className="row wrap"><h3 className="grow">{t.name}</h3>
        {t.ended ? <Badge tone={endTone(t.ended.code)}>{t.ended.code.startsWith('ACCEPTED') ? 'terms agreed' : 'ended'}</Badge> : <Badge tone="accent">in progress</Badge>}</div>
      {t.leverage.length > 0 && (
        <ul className="plain-list neg-notes" aria-label="What each side said about its position">
          {t.leverage.map((l, i) => <li key={i} className={l.by === 'supplier' ? 'sup' : 'buy'}>{l.text}</li>)}
        </ul>
      )}
      <ol className="plain-list neg-list">
        {t.steps.map((s, i) => {
          const buyer = s.by === 'buyer';
          return (
            <li key={i} className={`neg-step ${buyer ? 'buyer' : 'supplier'}`}>
              <div className="neg-bubble">
                {s.said ? <div className="neg-said">&ldquo;{s.said}&rdquo;</div> : null}
                <div className={s.said ? 'muted' : ''} style={s.said ? { fontSize: 12.5 } : undefined}>{s.text}</div>
                {(s.moved_pct && Number(s.moved_pct) > 0) && <div className="muted" style={{ fontSize: 12.5 }}>Moved {s.moved_pct}% from {buyer ? (buyerSide ? 'its' : 'your') : (buyerSide ? 'its' : 'your')} previous figure.</div>}
                {s.why && <div className="muted" style={{ fontSize: 12.5 }}>{s.why}</div>}
              </div>
            </li>
          );
        })}
      </ol>
      {!t.ended && t.remaining_gap_pct && Number(t.remaining_gap_pct) > 0 && <p className="muted">The two sides are {t.remaining_gap_pct}% apart.</p>}
      {t.ended && <div className={`callout ${t.ended.code.startsWith('ACCEPTED') ? 'ok' : 'info'}`}><div>{t.ended.said && <div className="neg-said">&ldquo;{t.ended.said}&rdquo;</div>}{t.ended.text}</div></div>}
      <Standing t={t} />
      {t.conduct.length > 0 && <div className="row wrap">{t.conduct.map((c, i) => <Badge key={i} tone="warn">{c.by}: {c.text}</Badge>)}</div>}
    </div>
  );
}

/** The negotiation as a conversation, per supplier, in the order it happened: each quote and counter, how far it moved, what each side said about its
 *  position, why a move was chosen, and how it ended. Read from the same code-built summary a person confirms, so both sides see one consistent story. */
export function Conversation({ projectId, title = 'The conversation' }: { projectId: string; title?: string }) {
  const q = useQuery({ queryKey: ['negotiation-conversation', projectId], queryFn: () => projects.negotiationSummary(projectId), refetchInterval: 8000 });
  if (q.isLoading) return <SkeletonList rows={3} h={48} />;
  if (q.isError) return <ErrorBox error={q.error} onRetry={() => void q.refetch()} />;
  const s = q.data;
  if (!s || !s.threads.length) return null;
  return (
    <section className="card pad stack" aria-label={title}>
      <div><h2>{title}</h2><p className="hint">{s.side === 'BUYER' ? 'One column per supplier: its quotes on the left, your agent\u2019s counters on the right.' : 'Your quotes on the left, the buyer\u2019s counters on the right.'}</p></div>
      <div className="neg-threads">{s.threads.map((t) => <Thread key={t.supplier_id} t={t} buyerSide={s.side === 'BUYER'} />)}</div>
    </section>
  );
}
