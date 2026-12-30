// Shared pieces. The verification badge is deliberately everywhere a
// workspace's data is shown: the level is derived server-side from artifacts
// on disk and the console never softens it.
export function Badge({ v }) {
  if (!v) return null;
  return (
    <span className={`badge ${v.level}`} title={v.meaning}>
      {v.level} · {v.meaning}
    </span>
  );
}

// A shared demo, or a viewer anywhere: the server would refuse these writes anyway.
// `viewer` is "demo" for someone who came in by the demo door, and "org" for a member.
export function ReadOnlyNote({ ws }) {
  if (!ws?.read_only) return null;
  if (ws.viewer) {
    return <p className="note">You are a viewer here. You can read everything and change nothing.
      {ws.shared ? " Asking a question needs the member role." : " Asking and running need the member role, and some changes need an admin."}
      {ws.viewer === "org" && " An admin of your org can change your role."}</p>;
  }
  return <p className="note">This demo is read only. You can read it and Ask it. To run or change
    anything, make a workspace from your own files.</p>;
}

export function Err({ e }) {
  return e ? <div className="err">{String(e.message || e)}</div> : null;
}

export function Rows({ columns, rows }) {
  return (
    <div className="scroll">
      <table>
        <thead><tr>{columns.map((c) => <th key={c}>{c}</th>)}</tr></thead>
        <tbody>
          {rows.map((r, i) => (
            <tr key={i}>{r.map((v, j) => <td className="mono" key={j}>{v === null ? "∅" : String(v)}</td>)}</tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
