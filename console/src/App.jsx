import { useCallback, useEffect, useState } from "react";
import { Badge, Err } from "./components.jsx";
import { api } from "./api.js";
import Pipeline from "./views/Pipeline.jsx";
import Explorer from "./views/Explorer.jsx";
import Ontology from "./views/Ontology.jsx";
import Approvals from "./views/Approvals.jsx";
import Audit from "./views/Audit.jsx";
import Ask from "./views/Ask.jsx";
import Sources from "./views/Sources.jsx";
import Loads from "./views/Loads.jsx";
import Agents from "./views/Agents.jsx";
import Governance from "./views/Governance.jsx";
import Principals from "./views/Principals.jsx";
import Organization from "./views/Organization.jsx";
import Platform from "./views/Platform.jsx";
import Discovery from "./views/Discovery.jsx";
import Boards from "./views/Boards.jsx";
import OrgPolicy from "./views/OrgPolicy.jsx";
import Training from "./views/Training.jsx";
import BIEmbed from "./views/BIEmbed.jsx";
import Onboarding from "./views/Onboarding.jsx";
import Login from "./views/Login.jsx";
import Join from "./views/onboarding/Join.jsx";
import Settings from "./views/settings/Settings.jsx";
import Security from "./views/settings/Security.jsx";
import { ResetPassword, VerifyEmail } from "./views/Links.jsx";
import { setCsrf, setPrincipal, getPrincipal } from "./api.js";

const VIEWS = [
  ["data", "Sources", Sources],
  ["pipeline", "Pipeline", Pipeline],
  ["loads", "Loads", Loads],
  ["explorer", "Data explorer", Explorer],
  ["semantic", "Ontology", Ontology],
  ["discovery", "Discovery", Discovery],
  ["ask", "Ask", Ask],
  ["boards", "Boards", Boards],
  ["bi", "BI embed", BIEmbed],
  ["agents", "Agents", Agents],
  ["training", "Training", Training],
  ["approvals", "Approvals", Approvals],
  ["audit", "Audit", Audit],
  ["governance", "Governance", Governance],
  ["principals", "Principals", Principals],
  ["organization", "Organization", Organization],
  ["orgpolicy", "Governance", OrgPolicy],
  ["platform", "Platform", Platform],
];
const PACK_GROUPS = [
  ["MAP", ["platform"]],
  ["DATA", ["data", "pipeline", "loads", "explorer"]],
  ["SEMANTIC", ["discovery", "semantic", "ask"]],
  ["OPERATE", ["boards", "bi", "agents", "training", "approvals", "audit"]],
  ["GOVERN", ["governance", "principals"]],
];
const ORG_GROUPS = [["MAP", ["platform"]], ["ORGANIZATION", ["organization", "orgpolicy"]]];
// A workspace from your own files has no agents yet (contract 3), so these two views have
// nothing to show. The rail says that instead of opening them to an error. Approvals stays:
// an action you accept in the wizard waits there for a second person.
const TENANT_HIDDEN = new Set(["agents", "training"]);
const TENANT_HIDDEN_REASON = "Agents and Training are hidden here. Your own workspace has no agents yet.";
const TENANT_GROUPS = PACK_GROUPS.map(([g, keys]) => [g, keys.filter((k) => !TENANT_HIDDEN.has(k))]);
const groupsFor = (kind) => (kind === "organization" ? ORG_GROUPS : kind === "workspace" ? TENANT_GROUPS : PACK_GROUPS);

function NewOrganization({ onCreated, startOpen = false }) {
  const [open, setOpen] = useState(startOpen);
  const [name, setName] = useState("");
  const [archetypes, setArchetypes] = useState([]);
  const [archetype, setArchetype] = useState("regional_retail_chain");
  const [size, setSize] = useState(16);
  const [seed, setSeed] = useState(7);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState(null);

  useEffect(() => { api.archetypes().then(setArchetypes).catch(() => {}); }, []);

  async function create() {
    setBusy(true); setErr(null);
    try {
      await api.createWorkspace({ name, archetype, size: Number(size), seed: Number(seed) });
      const made = name;
      setOpen(false); setName("");
      onCreated(made);
    } catch (e) { setErr(e); }
    setBusy(false);
  }

  if (!open) {
    return <button className="btn" onClick={() => setOpen(true)}>New organization</button>;
  }
  return (
    <div style={{ background: "var(--bg-1)", border: "1px solid var(--rule)",
                  borderRadius: "var(--rad)", maxWidth: 560, padding: "16px 18px" }}>
      <h3 style={{ margin: "0 0 4px" }}>New organization</h3>
      <p className="note" style={{ margin: "0 0 12px" }}>
        The scenario engine generates the whole org from a name, an archetype, a size and a
        seed: hierarchy, departments, data owners, approval chains. Same spec, same org,
        byte for byte.
      </p>
      <div className="row">
        <span>
          <label className="note" htmlFor="org-name">workspace name</label><br />
          <input id="org-name" onChange={(e) => setName(e.target.value)}
                 placeholder="lowercase slug, e.g. acme-goods"
                 style={{ width: 190 }} type="text" value={name} />
        </span>
        <span>
          <label className="note" htmlFor="org-arch">archetype</label><br />
          <select id="org-arch" onChange={(e) => setArchetype(e.target.value)} value={archetype}>
            {(archetypes.length ? archetypes : [{ name: "regional_retail_chain" }]).map((a) => (
              <option key={a.name} value={a.name}>{a.name}</option>
            ))}
          </select>
        </span>
        <span>
          <label className="note" htmlFor="org-size">stores (4 to 64)</label><br />
          <input id="org-size" max={64} min={4} onChange={(e) => setSize(e.target.value)}
                 style={{ width: 86 }} type="number" value={size} />
        </span>
        <span>
          <label className="note" htmlFor="org-seed">seed (same seed, same org)</label><br />
          <input id="org-seed" min={0} onChange={(e) => setSeed(e.target.value)}
                 style={{ width: 110 }} type="number" value={seed} />
        </span>
      </div>
      <div className="row">
        <button className="btn" disabled={busy || !name.trim()} onClick={create}>Create</button>
        <button className="btn ghost" onClick={() => setOpen(false)}>Cancel</button>
      </div>
      <Err e={err} />
    </div>
  );
}

const KIND_LABEL = { pack: "demo company", organization: "your organization", workspace: "your workspace" };

// An invite link is /console/#invite=<token>, and reset and verify links work the same
// way. A fragment never reaches a server log.
function linkToken(kind) {
  const m = new RegExp(`^#${kind}=(.+)$`).exec(location.hash);
  return m ? decodeURIComponent(m[1]) : null;
}
const inviteToken = () => linkToken("invite");

function onboarded() {
  try { return localStorage.getItem("iw.onboarded") === "1"; } catch { return true; }
}
function setOnboarded() {
  try { localStorage.setItem("iw.onboarded", "1"); } catch { /* fine */ }
}

export default function App() {
  const [workspaces, setWorkspaces] = useState(null);
  const [wsName, setWsName] = useState(null);
  const [view, setView] = useState(null);
  const [err, setErr] = useState(null);
  const [welcome, setWelcome] = useState(() => !onboarded());
  const [invite, setInvite] = useState(inviteToken);
  const [orgFormOpen, setOrgFormOpen] = useState(false);
  const [reset, setReset] = useState(() => linkToken("reset"));
  const [verify, setVerify] = useState(() => linkToken("verify"));
  // The session is an httpOnly cookie. Nothing about it is kept in the page or in
  // storage: on load the server says who this is, or nobody.
  const [session, setSession] = useState(null);
  const [booted, setBooted] = useState(false);
  const who = session?.principal ?? null;

  function signIn(s) {
    // The token in the answer is for API clients. The console drops it.
    const { token: _dropped, ...kept } = s;
    setCsrf(s.csrf);
    setPrincipal(s.principal);
    // A demo visitor is a viewer who cannot upload or make anything, so the setup tour has
    // nothing to offer them. Invited viewers still get it.
    if (s.demo) { setOnboarded(); setWelcome(false); }
    setSession(kept);
  }
  function forget() {
    try {
      localStorage.removeItem("iw.session");  // left by a console from before cookies
      localStorage.removeItem("iw.last");
      localStorage.removeItem("iw.onboarded");
    } catch { /* fine */ }
    setCsrf(null);
    setSession(null); setWsName(null); setView(null); setWelcome(true);
  }
  // The door shows once the answer has cleared the cookie. Before that a reload would still
  // be signed in. A server that says nothing gets five seconds.
  function endSession() {
    const enough = new Promise((done) => setTimeout(done, 5000));
    Promise.race([api.logout().catch(() => {}), enough]).then(forget);
  }
  function signOut() {
    endSession();
  }
  // The org is gone and so is the session. Logout still clears the dead cookie.
  function orgGone() {
    endSession();
  }

  // A mailed link opened in a tab that already shows the console changes only the hash.
  useEffect(() => {
    const read = () => { setReset(linkToken("reset")); setVerify(linkToken("verify")); setInvite(inviteToken()); };
    window.addEventListener("hashchange", read);
    return () => window.removeEventListener("hashchange", read);
  }, []);

  useEffect(() => {
    try { localStorage.removeItem("iw.session"); } catch { /* fine */ }
    api.authStatus().then((s) => { if (s.session) signIn(s.session); }, () => {}).finally(() => setBooted(true));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const refresh = useCallback(async () => {
    try {
      const w = await api.workspaces();
      setWorkspaces(w);
      setErr(null);
      return w;
    } catch (e) { setErr(e); return []; }
  }, []);
  // Workspaces need a session, so the first load waits for one.
  const setupFirst = !!session?.mfa_setup_required;
  useEffect(() => { if (session && !setupFirst) refresh(); }, [refresh, session?.org_id, session?.user_id, setupFirst]);
  const [devOpen, setDevOpen] = useState(false);
  useEffect(() => { api.authStatus().then((s) => setDevOpen(!!s.dev_open)).catch(() => {}); }, []);
  const devBadge = devOpen && (
    <span className="badge bad" style={{ position: "fixed", right: 12, top: 10, zIndex: 10 }}>dev open</span>
  );

  useEffect(() => {
    if (!wsName) return;
    try { localStorage.setItem("iw.last", JSON.stringify({ ws: wsName, view })); } catch { /* fine */ }
  }, [wsName, view]);
  useEffect(() => {
    if (!workspaces || wsName || welcome || !session) return;
    try {
      const last = JSON.parse(localStorage.getItem("iw.last") ?? "null");
      const w = last && workspaces.find((x) => x.name === last.ws);
      if (w) { setWsName(w.name); setView(last.view ?? (w.kind === "organization" ? "organization" : "pipeline")); }
    } catch { /* fine */ }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [workspaces, session, welcome]);

  const ws = workspaces?.find((w) => w.name === wsName) ?? null;
  const groups = groupsFor(ws?.kind);
  // A stored view, or a link on the platform map, can name a view this workspace hides.
  const hiddenHere = ws?.kind === "workspace" && TENANT_HIDDEN.has(view);
  const Active = hiddenHere ? null : VIEWS.find(([k]) => k === view)?.[2];

  function openWorkspace(w) {
    setWsName(w.name);
    setView(w.kind === "organization" ? "organization" : "pipeline");
  }

  function chooseStart(id) {
    setOnboarded(); setWelcome(false);
    const retail = workspaces?.find((w) => w.name === "retail") ?? workspaces?.[0];
    if (id === "demo" && retail) { openWorkspace(retail); return; }
    if (id === "org") { setOrgFormOpen(true); return; }
    if ((id === "byod" || id === "map") && retail) { setWsName(retail.name); setView("platform"); }
  }

  if (reset) {
    return (
      <main style={{ margin: "0 auto" }}>
        {devBadge}
        <ResetPassword token={reset} onDone={() => { history.replaceState(null, "", location.pathname); setReset(null); }} />
      </main>
    );
  }

  if (verify) {
    return (
      <main style={{ margin: "0 auto" }}>
        {devBadge}
        <VerifyEmail token={verify} onDone={() => { history.replaceState(null, "", location.pathname); setVerify(null); }} />
      </main>
    );
  }

  if (invite) {
    return (
      <main style={{ margin: "0 auto" }}>
        {devBadge}
        <Join onEnter={(s) => {
          history.replaceState(null, "", location.pathname);
          setInvite(null); setWelcome(true); signIn(s);
        }} token={invite} />
      </main>
    );
  }

  if (!booted) return <main style={{ margin: "0 auto" }}>{devBadge}</main>;

  if (!session) {
    return <main style={{ margin: "0 auto" }}>{devBadge}<Login onEnter={signIn} /></main>;
  }

  // The org requires two-step sign in and this account has not set it up. The server
  // refuses everything else, so the console shows the one screen that works.
  if (setupFirst) {
    return (
      <main style={{ margin: "0 auto", maxWidth: 720 }}>
        {devBadge}
        <h2>Set up two-step sign in</h2>
        <p className="sub">Your org <span className="mono">{session.org_slug}</span> requires it.
          Everything else opens once it is on.</p>
        <Security me={session} onRotated={signIn} required />
        <p className="note"><a href="#signout" onClick={(e) => { e.preventDefault(); signOut(); }}>sign out</a></p>
      </main>
    );
  }

  if (welcome && workspaces) {
    return (
      <main style={{ margin: "0 auto" }}>
        <Onboarding onChoose={chooseStart} onSignOut={signOut}
                    onSkip={() => { setOnboarded(); setWelcome(false); refresh(); }} />
      </main>
    );
  }

  return (
    <>
      {devBadge}
      <nav className="rail">
        <div className="mark"><b>Ironwright</b>legacy systems to governed agents</div>
        <button aria-current={view === null}
                onClick={() => { setView(null); setWsName(null); refresh(); }}>
          Workspaces
        </button>
        <button aria-current={view === "settings"}
                onClick={() => { setWsName(null); setView("settings"); }}>
          Settings
        </button>
        {ws && groups.map(([g, keys]) => (
          <div key={g}>
            <div className="railgroup">{g}</div>
            {keys.map((k) => {
              const [, label] = VIEWS.find(([vk]) => vk === k);
              return <button aria-current={view === k} key={k} onClick={() => setView(k)}>{label}</button>;
            })}
          </div>
        ))}
        {ws?.kind === "workspace" && (
          <p aria-label="views hidden here" className="note" style={{ margin: "12px 14px 0" }}>{TENANT_HIDDEN_REASON}</p>
        )}
        {ws && (
          <div className="ws">
            <div className="note" style={{ marginBottom: 4 }}>workspace</div>
            <select onChange={(e) => openWorkspace(workspaces.find((w) => w.name === e.target.value))}
                    value={ws.name}>
              {workspaces.map((w) => <option key={w.name} value={w.name}>{w.name}</option>)}
            </select>
            <div style={{ marginTop: 10 }}><Badge v={ws.verification} /></div>
            <p className="note" style={{ margin: "12px 0 0" }}>
              {session.email}{session.role === "viewer" && <> · viewer, read only</>}<br />acting as <span className="mono">{who}</span><br />
              <a href="#signout" onClick={(e) => { e.preventDefault(); signOut(); }}>sign out</a>
            </p>
          </div>
        )}
        {!ws && (
          <div className="ws">
            <p className="note" style={{ margin: 0 }}>
              {session.email}{session.role === "viewer" && <> · viewer, read only</>}<br />acting as <span className="mono">{who}</span><br />
              <a href="#signout" onClick={(e) => { e.preventDefault(); signOut(); }}>sign out</a>
            </p>
          </div>
        )}
      </nav>
      <main>
        <Err e={err} />
        {view === "settings" && <Settings onGone={orgGone} onRotated={signIn} onSignedOut={forget} />}
        {!ws && view !== "settings" && workspaces && (
          <>
            <h2>Workspaces</h2>
            <p className="sub">Each workspace is one company's whole migration: its legacy systems,
              lakehouse, ontology, agents and audit trail. The demo companies are provable
              end to end; the organizations are ones you created. The level beside each is
              derived from artifacts on this machine, never declared.</p>
            <div className="cards" style={{ marginBottom: 18 }}>
              {workspaces.map((w) => (
                <button className="card" key={w.name} onClick={() => openWorkspace(w)}>
                  <span>
                    <span className="kind">{KIND_LABEL[w.kind] ?? w.kind}</span><br />
                    <b>{w.title}</b>
                  </span>
                  <p>{w.decision}</p>
                  <Badge v={w.verification} />
                </button>
              ))}
            </div>
            <NewOrganization onCreated={async (name) => {
              setOrgFormOpen(false);
              const w = await refresh();
              const created = w.find((x) => x.name === name);
              if (created) openWorkspace(created);
            }} startOpen={orgFormOpen} />
            <p className="note" style={{ marginTop: 16 }}>
              Want your own data in here? <a href="#welcome" onClick={(e) => { e.preventDefault(); setWelcome(true); }}>
              Open the setup wizard</a>.
            </p>
          </>
        )}
        {hiddenHere && <p className="note">{TENANT_HIDDEN_REASON}</p>}
        {ws && Active && (
          <Active key={ws.name}
                  onDeleted={async () => { setWsName(null); setView(null); await refresh(); }}
                  refresh={refresh} setView={setView} ws={ws} />
        )}
      </main>
    </>
  );
}
