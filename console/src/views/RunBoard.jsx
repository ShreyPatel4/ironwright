import { useCallback, useEffect, useState } from "react";
import { api } from "../api.js";
import { Err, ReadOnlyNote, Rows } from "../components.jsx";

// The bridge run board and its approval card. Every number comes from the server; the
// gate decides, and this screen only shows what it decided and carries a human's answer.

const GATE_DETAIL = {
  tests: (g) => (g.failed.length ? `failed: ${g.failed.join(", ")}` : `${g.ran} ran, none failed`),
  contract: (g) => `fit ${g.fit}${g.missing.length ? `, missing ${g.missing.join(", ")}` : ""}`,
  dq: (g) => `pass rate ${g.rate} against ${g.threshold}`,
  lineage: (g) => `coverage ${g.before} to ${g.after}`,
  cost: (g) => `${g.rows_out} rows out of ${g.rows_in} in, ratio ${g.ratio} against ${g.budget}`,
  compliance: (g) => [g.purpose ? `purpose: ${g.purpose}` : "no purpose declared",
    g.masked.length ? `masked ${g.masked.join(", ")}` : null,
    g.unmasked.length ? `unmasked ${g.unmasked.join(", ")}` : null].filter(Boolean).join(". "),
};

// One row per thing that differs. A fixed width field is a place in the line, and a file
// without a header takes its names by position.
function readingRows({ was, now }) {
  const flat = (r) => Object.fromEntries(Object.entries(r ?? {}).flatMap(([k, v]) => {
    if (k === "fields") return v.map((f) => [`column ${f.name}`, `from ${f.start + 1}, ${f.width} wide`]);
    if (k === "names") return v.map((n, i) => [`column ${n}`, `position ${i + 1}`]);
    return [[k, k === "delimiter" ? JSON.stringify(v) : String(v)]];
  }));
  const [a, b] = [flat(was), flat(now)];
  return [...new Set([...Object.keys(a), ...Object.keys(b)])].filter((k) => a[k] !== b[k])
    .map((k) => [k, a[k] ?? (was ? "not there" : "not on record"), b[k] ?? "not there"]);
}

function Pass({ ok }) {
  return <span className={`badge ${ok ? "ok" : "bad"}`}>{ok ? "pass" : "fail"}</span>;
}

function Samples({ title, tables }) {
  return Object.entries(tables || {}).map(([name, rows]) => (
    <div key={`${title}-${name}`}>
      <p className="note">{title} · {name}</p>
      {rows.length ? <Rows columns={Object.keys(rows[0])} rows={rows.map((r) => Object.values(r))} />
        : <p className="note">no rows</p>}
    </div>
  ));
}

// Who may do what is the workspace's own policy. This gives or takes back one exact rule,
// and shows it first. A rule somebody wrote by hand is shown and never changed.
function Permit({ ws, permit, onChanged }) {
  const [err, setErr] = useState(null);
  const [busy, setBusy] = useState(false);

  async function set(allow) {
    setErr(null); setBusy(true);
    try { await api.bridgePermit(ws.name, permit.layer, allow); onChanged(); }
    catch (e) { setErr(e); } finally { setBusy(false); }
  }

  // A rule with a condition depends on the change, so the board cannot answer for all of them.
  const perChange = permit.per_change.length > 0;
  return (
    <section aria-label={`permit for ${permit.layer}`}>
      <h3>May the agent put an approved {permit.layer} change live?</h3>
      <div className="row">
        <span className={`badge ${permit.allowed && !perChange ? "ok" : "hold"}`}>
          {perChange ? "decided per change" : permit.allowed ? "permitted" : "not permitted"}</span>
        <span className="note">{perChange ? `by ${permit.per_change.join(", ")}` : permit.reason}</span>
        {!ws.read_only && !permit.allowed && !permit.forbidden && !perChange && (
          <button className="btn" disabled={busy} onClick={() => set(true)}>Permit it</button>)}
        {!ws.read_only && permit.given && (
          <button className="btn ghost" disabled={busy} onClick={() => set(false)}>Take the permit back</button>)}
      </div>
      <p className="note">
        {perChange ? "Your own policy has a rule with a condition. Each card says whether it applies."
          : permit.allowed ? "Each change still needs a second admin to approve its card."
          : permit.forbidden ? "I cannot permit it from here."
            : "Until then nobody can approve a change. Each one still needs a second admin after that."}
        {!permit.forbidden && !perChange && <> The rule: <span className="mono">
          {permit.rule.effect} {permit.rule.principal} {permit.rule.action}</span>.</>}
      </p>
      <Err e={err} />
    </section>
  );
}

function Card({ ws, card, onDecided }) {
  const [reason, setReason] = useState("");
  const [err, setErr] = useState(null);
  const decided = card.decision;
  const unfinished = card.unfinished;

  async function decide(decision) {
    setErr(null);
    try {
      onDecided(await api.bridgeDecide(ws.name, card.card_id,
        { decision, content_hash: card.content_hash, reason }));
    } catch (e) { setErr(e); }
  }

  return (
    <section aria-label="approval card">
      <h3>{card.kind === "stuck" ? "Stuck after three attempts" : "Promotion"} into {card.layer}</h3>
      <p className="note">
        <span className="mono">{card.card_id}</span> · {card.tables.join(", ")} · drafted by{" "}
        <span className="mono">{card.agent}</span> for <span className="mono">{card.requested_by}</span> ·
        hash <span className="mono">{card.content_hash.slice(0, 12)}</span>
      </p>
      {card.note && <p className="note">{card.note}</p>}
      {(card.chosen_by ?? []).length > 0 && (
        <p className="note">What this draft is made from changed after it was asked for, or since the last approval. {card.chosen_by.includes("unknown")
          ? "I have no record of who changed it, so nobody can approve it. Start a new run. If the new card says the same, put the approved layout back and change it again."
          : <>These people changed it and cannot approve it: <span className="mono">{card.chosen_by.join(", ")}</span>.</>}</p>)}

      <h3>Scores</h3>
      <div className="scroll"><table>
        <thead><tr><th>gate</th><th>result</th><th>detail</th><th>evidence</th></tr></thead>
        <tbody>
          {Object.entries(card.scores).map(([g, s]) => (
            <tr key={g}>
              <td>{g}</td><td><Pass ok={s.passed} /></td>
              <td>{GATE_DETAIL[g] ? GATE_DETAIL[g](s) : ""}</td>
              <td className="mono">{s.evidence}</td>
            </tr>
          ))}
        </tbody>
      </table></div>

      {card.attempts.length > 1 && (
        <>
          <h3>Attempts</h3>
          <Rows columns={["cycle", "attempt", "passed", "failed gates", "note"]}
                rows={card.attempts.map((a) => [a.cycle, a.attempt, a.passed ? "yes" : "no",
                  a.failed.join(", ") || "none", a.note])} />
        </>
      )}

      <h3>Diff</h3>
      {Object.keys(card.diff).length === 0 ? <p className="note">No change to the live models.</p> :
        Object.entries(card.diff).map(([f, d]) => <pre className="mono" key={f}>{d}</pre>)}

      {Object.keys(card.reads_changed ?? {}).length > 0 && (
        <section aria-label="how the files are read">
          <h3>How the files are read</h3>
          <p className="note">This changed since a person last approved these tables. The SQL can stay the same and
            still read something else, so check that each column holds what its name says.</p>
          {Object.entries(card.reads_changed).map(([s, r]) => (
            <div key={s}>
              <p className="note mono">{s}</p>
              <Rows columns={["what", "approved", "this change"]} rows={readingRows(r)} />
            </div>))}
        </section>
      )}

      <h3>Before and after, on the sample</h3>
      <p className="note">Columns I tagged as personal data show as [masked] here, whatever the change does. I tag by
        name and by value, so read the other columns before you approve.</p>
      <Samples title="before" tables={card.samples.before} />
      <Samples title="after" tables={card.samples.after} />

      <h3>Evidence</h3>
      <p className="mono">{card.evidence.join("  ")}</p>

      <Err e={err} />
      {decided ? (
        <p aria-live="polite" className="note">
          {decided.decision === "approve" ? "Approved" : "Rejected"} by <span className="mono">{decided.by}</span>
          {decided.reason ? `: ${decided.reason}` : ""}
          {unfinished && !ws.read_only && <>. The promotion did not finish.{" "}
            <button className="btn" onClick={() => decide("approve")}>Try again</button></>}
        </p>
      ) : null}
      {(!decided || unfinished) && !ws.read_only && (
        <div className="row">
          <label className="note" htmlFor="reject-reason">reason</label>
          <input id="reject-reason" onChange={(e) => setReason(e.target.value)}
                 placeholder="what the agent should change" style={{ minWidth: 260 }}
                 type="text" value={reason} />
          {!decided && <button className="btn" disabled={!card.passed || card.permit?.allowed === false}
            onClick={() => decide("approve")}>Approve</button>}
          <button className="btn danger" disabled={!reason.trim()} onClick={() => decide("reject")}>Reject</button>
          {!card.passed && <span className="note">A stuck change cannot be approved. Reject it with a reason.</span>}
          {card.passed && card.permit?.allowed === false && (
            <span className="note">The policy does not permit this promotion yet: {card.permit.reason}.</span>)}
        </div>
      )}
    </section>
  );
}

export default function RunBoard({ ws }) {
  const [board, setBoard] = useState(null);
  const [card, setCard] = useState(null);
  const [last, setLast] = useState(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState(null);

  const load = useCallback(() => {
    api.bridgeBoard(ws.name).then(setBoard).catch(setErr);
  }, [ws.name]);
  useEffect(() => { setBoard(null); setCard(null); setLast(null); setErr(null); load(); }, [load]);

  async function open(id) {
    setErr(null);
    try { setCard(await api.bridgeCard(ws.name, id)); } catch (e) { setErr(e); }
  }

  async function startRun() {
    setErr(null); setBusy(true);
    try {
      const out = await api.bridgeRun(ws.name);
      setLast(`run ${out.run_id} is ${out.state}`);
      load();
      if (out.card_id) open(out.card_id);
    } catch (e) { setErr(e); } finally { setBusy(false); }
  }

  function permitChanged() {
    load();
    if (card) open(card.card_id);  // the card says whether it can be approved
  }

  function decided(out) {
    setLast(`decision recorded, run ${out.run.run_id} is ${out.run.state}` +
      (out.run.refused ? `, refused: ${out.run.refused}` : ""));
    setCard(null);
    load();
  }

  const agents = board?.agents ?? [];
  const cell = (layer, agent) => board.cells.find((c) => c.layer === layer && c.agent === agent);

  return (
    <>
      <h2>Run board</h2>
      <p className="sub">Agents draft pipeline changes. I stage each one on a sample in a sandbox, score it
        with fixed gates, and send it back to the agent when it falls short, up to three times. Every change
        that passes, or gets stuck, comes here as one card. No run reaches a live model until a person who did
        not ask for it approves.</p>
      <Err e={err} />
      <ReadOnlyNote ws={ws} />
      <div className="row">
        {!ws.read_only && <button className="btn" disabled={busy} onClick={startRun}>
          {busy ? "Running" : "Draft silver from the silver draft"}</button>}
        <button className="btn ghost" onClick={load}>Refresh</button>
        {last && <span aria-live="polite" className="note">{last}</span>}
      </div>

      {board && (
        <>
          <h3>Layers by agent</h3>
          {agents.length === 0 ? <p className="note">No runs yet.</p> : (
            <div className="scroll"><table aria-label="run board">
              <thead><tr><th>layer</th>{agents.map((a) => <th className="mono" key={a}>{a}</th>)}</tr></thead>
              <tbody>
                {board.layers.map((l) => (
                  <tr key={l}>
                    <td>{l}</td>
                    {agents.map((a) => {
                      const c = cell(l, a);
                      return <td className="mono" key={a}>{c ? (
                        <>{c.runs} runs · {Object.entries(c.states).map(([s, n]) => `${n} ${s}`).join(", ")}
                          <br />{c.retries} retries · {c.escalations} escalations</>) : "·"}</td>;
                    })}
                  </tr>
                ))}
              </tbody>
            </table></div>
          )}

          {(board.permits ?? []).map((p) => <Permit key={p.layer} onChanged={permitChanged} permit={p} ws={ws} />)}

          <h3>Waiting on a human</h3>
          {board.queue.length === 0 ? <p className="note">Queue empty. Nothing is waiting.</p> : (
            <div className="scroll"><table aria-label="queue">
              <thead><tr><th>card</th><th>kind</th><th>tables</th><th>requested by</th><th></th></tr></thead>
              <tbody>
                {board.queue.map((q) => (
                  <tr key={q.card_id}>
                    <td className="mono">{q.card_id}</td><td>{q.unfinished ? "approved, not finished" : q.kind}</td>
                    <td className="mono">{q.tables.join(", ")}</td><td className="mono">{q.requested_by}</td>
                    <td><button className="btn ghost" onClick={() => open(q.card_id)}>Open card</button></td>
                  </tr>
                ))}
              </tbody>
            </table></div>
          )}

          {card && <Card card={card} onDecided={decided} ws={ws} />}

          {board.runs.length > 0 && (
            <>
              <h3>Runs</h3>
              <Rows columns={["run", "layer", "state", "attempt", "cycle", "evaluations"]}
                    rows={board.runs.map((r) => [r.run_id, r.layer, r.state, r.attempt, r.cycle,
                      r.evaluations.map((e) => (e.passed ? "pass" : `fail (${e.failed.join(", ")})`)).join(" → ")])} />
            </>
          )}
        </>
      )}
    </>
  );
}
