import type { Negotiation as Neg } from '../api/types';
import { approvalTitle } from '../lib/friendly';
import { priceText } from '../lib/offers';
import { Conversation } from './Conversation';

/** How the agents negotiated: every quote and counter in order, who chose each move, the buyer's own limits, and when a person is asked. */
export function Negotiation({ data, pid }: { data?: Neg; pid: string }) {
  if (!data || !data.threads.length) return null;
  const l = data.limits;
  return (
    <section className="card pad stack" aria-label="How the agents negotiated">
      <div><h2>How the agents negotiated</h2><p className="hint">{data.agents_decide}</p></div>
      {l && (
        <dl className="facts" aria-label="Your negotiation limits">
          {l.target_unit_price && <div><dt>Your target price</dt><dd>{priceText(l.target_unit_price)}</dd></div>}
          {l.highest_unit_price && <div><dt>Highest price your agent may accept</dt><dd>{priceText(l.highest_unit_price)}</dd></div>}
          {l.max_rounds != null && <div><dt>Most rounds</dt><dd>{l.max_rounds}</dd></div>}
          {l.min_step_pct != null && <div><dt>Smallest move per counter</dt><dd>{l.min_step_pct}%</dd></div>}
        </dl>
      )}
      <Conversation projectId={pid} title="How the agents negotiated, round by round" />
      <details className="neg-when"><summary>When a person has to decide</summary>
        <ul className="plain-list">{data.when_a_person_decides.map((w) => <li key={w.kind}><b>{approvalTitle(w.kind)}</b><div className="muted" style={{ fontSize: 12.5 }}>{w.text}</div></li>)}</ul>
        <p className="muted" style={{ fontSize: 12.5 }}>Everything else is settled by the agents and the rules, and recorded.</p>
      </details>
    </section>
  );
}
