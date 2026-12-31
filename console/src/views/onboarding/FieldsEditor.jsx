import { useEffect, useState } from "react";
import { api } from "../../api.js";
import { Err } from "../../components.jsx";
import { JobState, Loading, useJob } from "./shared.jsx";

/* Where one field ends and the next begins, for a fixed width file. I guess it from how the
   columns line up, and two text fields that touch look like one. The person has the copybook.
   Saving profiles the files again, so the types, the keys and the cleaning follow the fields. */

const RULER = 10;
// A tab or a control character is one position in the record and has no fixed width on screen.
const shown = (text) => text.replace(/[\u0000-\u001f\u007f-\u009f]/g, "·");
// By character and not by UTF-16 unit, as the server cuts.
const cut = (line, f) => Array.from(line).slice(f.start, f.start + f.width).join("");
const whole = (n) => Number.isInteger(n);

export function fieldProblems(fields, length) {
  const out = [];
  if (fields.length === 0) out.push("Keep at least one field.");
  const names = fields.map((f) => f.name);
  for (const n of new Set(names.filter((x, i) => names.indexOf(x) !== i))) out.push(`Two fields are named ${n || "nothing"}.`);
  for (const f of fields) {
    if (!/^[a-z][a-z0-9_]{0,62}$/.test(f.name)) {
      out.push(`${f.name || "An empty name"} is not a usable field name. Use lowercase letters, digits and underscores.`);
    }
    if (!whole(f.start) || f.start < 0 || !whole(f.width) || f.width < 1) out.push(`${f.name} needs a first position and a length of at least 1.`);
    else if (f.start + f.width > length) out.push(`${f.name} ends after the line does. A line has ${length} characters.`);
  }
  const inOrder = [...fields].sort((a, b) => a.start - b.start);
  inOrder.slice(1).forEach((f, i) => {
    if (inOrder[i].start + inOrder[i].width > f.start) out.push(`${inOrder[i].name} runs into ${f.name}.`);
  });
  return out;
}

function Lines({ fields, length, lines }) {
  const marks = Array.from({ length: Math.ceil(length / RULER) }, (_, i) => String(i * RULER + 1).padEnd(RULER)).join("");
  // Every piece of the line, in a field or between two, so nothing is hidden.
  const pieces = [];
  let at = 0;
  for (const f of [...fields].sort((a, b) => a.start - b.start)) {
    if (!whole(f.start) || !whole(f.width) || f.start < at || f.width < 1) continue;
    if (f.start > at) pieces.push({ start: at, width: f.start - at });
    pieces.push(f);
    at = f.start + f.width;
  }
  if (at < length) pieces.push({ start: at, width: length - at });
  return (
    <div className="scroll">
      <pre aria-label="lines of the file" className="mono" style={{ margin: 0 }}>
        <span style={{ color: "var(--ink-2)" }}>{marks}</span>{"\n"}
        {lines.map((line, i) => (
          <span key={i}>
            {pieces.map((p) => (
              <span key={p.start} style={p.name === undefined ? { opacity: 0.4 }
                : { boxShadow: "inset 1px 0 0 var(--accent)" }}>{shown(cut(line, p))}</span>
            ))}{"\n"}
          </span>
        ))}
      </pre>
    </div>
  );
}

export default function FieldsEditor({ upload, source, layouts, onClose, onSaved }) {
  const file = source.upload.split("/").at(-1);
  const [fields, setFields] = useState(source.layout.fields ?? null);
  const [sample, setSample] = useState(null);
  const [jobId, setJobId] = useState(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState(null);
  const { job, err: pollErr } = useJob(jobId);

  useEffect(() => {
    api.uploadLines(upload.id, file).then((got) => {
      setSample(got);
      // A file I read as one text column has no fields yet, so it starts as one.
      setFields((now) => now ?? [{ name: "field_1", start: 0, width: got.length }]);
    }).catch(setErr);
  }, [upload.id, file]);

  useEffect(() => {
    if (job?.state === "succeeded") onSaved();
    if (job?.state === "failed" || job?.state === "cancelled") { setErr(job.error ?? "The profile job was cancelled."); setBusy(false); }
  }, [job?.state]);

  const set = (i, patch) => setFields(fields.map((f, j) => (j === i ? { ...f, ...patch } : f)));
  const number = (text) => (text === "" ? NaN : Number(text));

  function split(i) {
    const f = fields[i];
    const left = Math.ceil(f.width / 2);
    const taken = new Set(fields.map((x) => x.name));
    let n = fields.length + 1;
    while (taken.has(`field_${n}`)) n += 1;
    setFields([...fields.slice(0, i), { ...f, width: left },
      { name: `field_${n}`, start: f.start + left, width: f.width - left }, ...fields.slice(i + 1)]);
  }

  async function save() {
    setBusy(true); setErr(null);
    try {
      const clean = fields.map(({ name, start, width }) => ({ name, start, width }));
      setJobId((await api.startProfile(upload.id, { ...layouts, [file]: clean })).id);
    } catch (e) { setErr(e); setBusy(false); }
  }

  const none = sample && sample.length === 0;
  const wrong = sample && fields && !none ? fieldProblems(fields, sample.length) : [];
  return (
    <div aria-label={`fields of ${source.name}`} role="group" style={{ borderTop: "1px solid var(--rule)", marginTop: 12, paddingTop: 12 }}>
      <p className="note" style={{ marginTop: 0 }}>Set the fields from your copybook. Positions count from 1.
        Saving reads the file again, so set the fields before you change its columns.</p>
      {!sample && !err && <Loading what="the first lines" />}
      {none && <p className="note">The lines of this file do not share one length, so it cannot be cut by position.</p>}
      {sample && fields && !none && (
        <>
          <Lines fields={fields} length={sample.length} lines={sample.lines} />
          <div className="scroll" style={{ marginTop: 10 }}>
            <table>
              <thead><tr><th>field</th><th>first position</th><th>length</th><th>what it holds</th><th /></tr></thead>
              <tbody>
                {fields.map((f, i) => (
                  <tr key={i}>
                    <td><input aria-label={`field ${i + 1} name`} disabled={busy} onChange={(e) => set(i, { name: e.target.value })}
                               style={{ width: 130 }} type="text" value={f.name} /></td>
                    <td><input aria-label={`field ${i + 1} first position`} disabled={busy} min={1}
                               onChange={(e) => set(i, { start: number(e.target.value) - 1 })} style={{ width: 70 }}
                               type="number" value={Number.isNaN(f.start) ? "" : f.start + 1} /></td>
                    <td><input aria-label={`field ${i + 1} length`} disabled={busy} min={1}
                               onChange={(e) => set(i, { width: number(e.target.value) })} style={{ width: 70 }}
                               type="number" value={Number.isNaN(f.width) ? "" : f.width} /></td>
                    <td className="mono" data-testid={`field-${i + 1}-values`}>
                      {[...new Set(sample.lines.map((l) => shown(cut(l, f)).trim()).filter(Boolean))].slice(0, 3).join(", ")}
                    </td>
                    <td style={{ whiteSpace: "nowrap" }}>
                      <button aria-label={`split field ${i + 1}`} className="btn ghost" disabled={busy || !(f.width > 1)}
                              onClick={() => split(i)} type="button">Split</button>{" "}
                      <button aria-label={`remove field ${i + 1}`} className="btn ghost" disabled={busy || fields.length === 1}
                              onClick={() => setFields(fields.filter((_, j) => j !== i))} type="button">Remove</button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {wrong.map((w) => <div className="err" key={w}>{w}</div>)}
        </>
      )}
      {jobId && <JobState job={job} />}
      <Err e={err || pollErr} />
      <div className="row" style={{ marginTop: 10 }}>
        {sample && !none && (
          <button className="btn" disabled={busy || wrong.length > 0} onClick={save} type="button">
            {busy ? "Reading the file again…" : "Use these fields"}
          </button>
        )}
        <button className="btn ghost" disabled={busy} onClick={onClose} type="button">Close</button>
      </div>
    </div>
  );
}
