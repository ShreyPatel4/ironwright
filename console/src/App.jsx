import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Badge, Err } from "./components.jsx";
import { api } from "./api.js";
import { parse, useRoute } from "./route.js";
import Pipeline from "./views/Pipeline.jsx";
import Explorer from "./views/Explorer.jsx";
import Ontology from "./views/Ontology.jsx";
import Approvals from "./views/Approvals.jsx";
import RunBoard from "./views/RunBoard.jsx";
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
import Gold from "./views/Gold.jsx";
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
  ["gold", "Gold", Gold],
  ["explorer", "Data explorer", Explorer],
  ["semantic", "Ontology", Ontology],
  ["discovery", "Discovery", Discovery],
  ["ask", "Ask", Ask],
  ["boards", "Boards", Boards],
  ["bi", "BI embed", BIEmbed],
  ["agents", "Agents", Agents],
  ["training", "Training", Training],
  ["approvals", "Approvals", Approvals],
  ["bridge", "Run board", RunBoard],
  ["audit", "Audit", Audit],
  ["governance", "Governance", Governance],
  ["principals", "Principals", Principals],
  ["organization", "Organization", Organization],
  ["orgpolicy", "Governance", OrgPolicy],
  ["platform", "Platform", Platform],
];
const VIEW_KEYS = VIEWS.map(([k]) => k);
const labelOf = (view) => VIEWS.find(([k]) => k === view)?.[1];
// The address this moment. Work that ends late asks this, because its own render is old by then.
const whereNow = () => parse(location.hash, VIEW_KEYS);
const firstView = (w) => (w.kind === "organization" ? "organization" : "pipeline");
const PACK_GROUPS = [
  ["MAP", ["platform"]],
  ["DATA", ["data", "pipeline", "loads", "gold", "explorer"]],
  ["SEMANTIC", ["discovery", "semantic", "ask"]],
  ["OPERATE", ["boards", "bi", "agents", "training", "approvals", "bridge", "audit"]],
  ["GOVERN", ["governance", "principals"]],
];
// The bridge works on your own uploads. A demo pack has no gold contract and no runs, so
// these two show on a tenant workspace only.
const WORKSPACE_ONLY = new Set(["gold", "bridge"]);
const WORKSPACE_ONLY_REASON = "This view is for a workspace made from your own files. This company has none of it.";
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
      // The server may give it another name, with your org in front.
      const { name: made } = await api.createWorkspace({ name, archetype, size: Number(size), seed: Number(seed) });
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

function onboarded() {
  try { return localStorage.getItem("iw.onboarded") === "1"; } catch { return true; }
}
function setOnboarded() {
  try { localStorage.setItem("iw.onboarded", "1"); } catch { /* fine */ }
}
function lastPlace() {
  try { return JSON.parse(localStorage.getItem("iw.last") ?? "null"); } catch { return null; }
}

export default function App() {
  const [workspaces, setWorkspaces] = useState(null);
  const [route, go] = useRoute(VIEW_KEYS);
  const [err, setErr] = useState(null);
  const [orgFormOpen, setOrgFormOpen] = useState(false);
  const wsName = route.at === "ws" ? route.ws : null;
  const view = route.at === "ws" ? route.view : null;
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
    if (s.demo) {
      setOnboarded();
      if (route.at === "setup") go({ at: null }, { replace: true });
    }
    // An invite can move an open console to another org. The old org's list goes at once.
    if (session && (session.org_id !== s.org_id || session.user_id !== s.user_id)) {
      asking.current += 1;
      setWorkspaces(null);
    }
    setSession(kept);
  }
  function forget() {
    try {
      localStorage.removeItem("iw.session");  // left by a console from before cookies
      localStorage.removeItem("iw.last");
      localStorage.removeItem("iw.onboarded");
    } catch { /* fine */ }
    setCsrf(null);
    asking.current += 1;
    setSession(null); setWorkspaces(null);
    go({ at: null }, { replace: true });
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

  useEffect(() => {
    try { localStorage.removeItem("iw.session"); } catch { /* fine */ }
    api.authStatus().then((s) => { if (s.session) signIn(s.session); }, () => {}).finally(() => setBooted(true));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Only the newest answer counts. One that a sign out overtook would show the next person
  // this org's list.
  const asking = useRef(0);
  const refresh = useCallback(async () => {
    const mine = ++asking.current;
    try {
      const w = await api.workspaces();
      if (mine !== asking.current) return w;
      setWorkspaces(w);
      setErr(null);
      return w;
    } catch (e) { if (mine === asking.current) setErr(e); return []; }
  }, []);
  // Workspaces need a session, so the first load waits for one.
  const setupFirst = !!session?.mfa_setup_required;
  useEffect(() => { if (session && !setupFirst) refresh(); }, [refresh, session?.org_id, session?.user_id, setupFirst]);
  // The list is read again each time it comes on screen, by a click or by Back.
  const listing = route.at === "workspaces" || route.at === "short";
  useEffect(() => { if (listing && session && !setupFirst) refresh(); }, [listing]);
  const [devOpen, setDevOpen] = useState(false);
  useEffect(() => { api.authStatus().then((s) => setDevOpen(!!s.dev_open)).catch(() => {}); }, []);
  const devBadge = devOpen && (
    <span className="badge bad" style={{ position: "fixed", right: 12, top: 10, zIndex: 10 }}>dev open</span>
  );

  // An address that names no screen, or only half of one, gets the rest here. It replaces
  // the entry, so Back never lands on the half address.
  useEffect(() => {
    if (!session || setupFirst) return;
    const settle = (to) => go(to, { replace: true });
    if (!route.at && !onboarded()) { settle({ at: "setup" }); return; }
    if (!workspaces) return;
    const named = (name) => workspaces.find((w) => w.name === name);
    if (route.at === "ws" && !route.view) {
      const w = named(route.ws);
      if (w) settle({ at: "ws", ws: w.name, view: firstView(w) });
      return;
    }
    if (route.at && route.at !== "short") return;
    const last = lastPlace();
    let w = last && named(last.ws);
    if (route.at === "short") {
      const own = workspaces.filter((x) => x.kind === "workspace");
      w = w || (own.length === 1 ? own[0] : null);
      if (w) settle({ at: "ws", ws: w.name, view: route.view });
      return;  // with no workspace to pick, the list asks which one
    }
    settle(w ? { at: "ws", ws: w.name, view: VIEW_KEYS.includes(last.view) ? last.view : firstView(w) }
      : { at: "workspaces" });
  }, [go, route, session, setupFirst, workspaces]);

  // A viewer may write nowhere, so every view gets a workspace that says read only.
  const viewer = session?.role === "viewer" ? (session.demo ? "demo" : "org") : null;
  const found = workspaces?.find((w) => w.name === wsName) ?? null;
  const ws = useMemo(() => (found && viewer ? { ...found, shared: found.read_only, read_only: true, viewer } : found), [found, viewer]);
  // Only a place that exists is worth remembering. A dead link does not replace it.
  const place = ws && view ? JSON.stringify({ ws: ws.name, view }) : null;
  useEffect(() => {
    if (!place) return;
    try { localStorage.setItem("iw.last", place); } catch { /* fine */ }
  }, [place]);
  const groups = groupsFor(ws?.kind);
  // A stored view, or a link on the platform map, can name a view this workspace hides.
  const hiddenHere = ws?.kind === "workspace" && TENANT_HIDDEN.has(view);
  const notHere = !!ws && ws.kind !== "workspace" && WORKSPACE_ONLY.has(view);
  const Active = hiddenHere || notHere ? null : VIEWS.find(([k]) => k === view)?.[2];

  // The list on this page can be older than the address. I look once more before I say
  // that a workspace is not there.
  const unknown = session && !setupFirst && workspaces && wsName && !ws ? wsName : null;
  const [lookedFor, setLookedFor] = useState(null);
  useEffect(() => {
    setLookedFor(null);
    if (!unknown) return undefined;
    let current = true;
    refresh().then(() => { if (current) setLookedFor(unknown); });
    return () => { current = false; };
  }, [refresh, unknown]);

  const openView = useCallback((v) => go({ at: "ws", ws: wsName, view: v }), [go, wsName]);
  function openWorkspace(w, v = null) {
    // A short link is half an address. The answer replaces it, or Back would ask again.
    go({ at: "ws", ws: w.name, view: v ?? firstView(w) }, { replace: whereNow().at === "short" });
  }
  const setStep = useCallback((tab, how) => go({ at: "setup", tab }, how), [go]);

  function chooseStart(id) {
    setOnboarded();
    const retail = workspaces?.find((w) => w.name === "retail") ?? workspaces?.[0];
    if (id === "demo" && retail) { openWorkspace(retail); return; }
    if ((id === "byod" || id === "map") && retail) { openWorkspace(retail, "platform"); return; }
    if (id === "org") setOrgFormOpen(true);
    go({ at: "workspaces" });
  }

  // A used link leaves no entry behind, so its token is not in the history.
  const linkDone = () => go({ at: null }, { replace: true });
  if (route.at === "reset") {
    return (
      <main style={{ margin: "0 auto" }}>
        {devBadge}
        <ResetPassword token={route.token} onDone={linkDone} />
      </main>
    );
  }

  if (route.at === "verify") {
    return (
      <main style={{ margin: "0 auto" }}>
        {devBadge}
        <VerifyEmail token={route.token} onDone={linkDone} />
      </main>
    );
  }

  if (route.at === "invite") {
    return (
      <main style={{ margin: "0 auto" }}>
        {devBadge}
        <Join onEnter={(s) => { go({ at: "setup" }, { replace: true }); signIn(s); }} token={route.token} />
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

  if (route.at === "setup" && workspaces) {
    return (
      <main style={{ margin: "0 auto" }}>
        <Onboarding onChoose={chooseStart} onSignOut={signOut} setStep={setStep} step={route.tab}
                    onSkip={() => { setOnboarded(); go({ at: "workspaces" }); }} />
      </main>
    );
  }

  return (
    <>
      {devBadge}
      <nav className="rail">
        <div className="mark"><b>Ironwright</b>legacy systems to governed agents</div>
        <button aria-current={route.at === "workspaces" || route.at === "short"}
                onClick={() => { go({ at: "workspaces" }); if (listing) refresh(); }}>
          Workspaces
        </button>
        <button aria-current={route.at === "settings"} onClick={() => go({ at: "settings" })}>
          Settings
        </button>
        {ws && groups.map(([g, keys]) => (
          <div key={g}>
            <div className="railgroup">{g}</div>
            {keys.filter((k) => !WORKSPACE_ONLY.has(k) || ws.kind === "workspace").map((k) => {
              const [, label] = VIEWS.find(([vk]) => vk === k);
              return <button aria-current={view === k} key={k} onClick={() => openView(k)}>{label}</button>;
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
        {route.at === "settings" && (
          <Settings onGone={orgGone} onRotated={signIn} onSignedOut={forget} setTab={(tab) => go({ at: "settings", tab })}
                    tab={route.tab} />
        )}
        {unknown && lookedFor === unknown && !err && (
          <div data-testid="no-such-workspace">
            <h2>No workspace here</h2>
            <p className="sub">This link opens a workspace called <span className="mono">{unknown}</span>. Your
              org has none by that name. It may be gone, or it may belong to another org.</p>
            <button className="btn" onClick={() => go({ at: "workspaces" })}>See your workspaces</button>
          </div>
        )}
        {(route.at === "workspaces" || route.at === "short") && workspaces && (
          <>
            <h2>Workspaces</h2>
            {route.at === "short" && <p>Pick a workspace to open {labelOf(route.view)}.</p>}
            <p className="sub">Each workspace is one company's whole migration: its legacy systems,
              lakehouse, ontology, agents and audit trail. The demo companies are provable
              end to end; the organizations are ones you created. The level beside each is
              derived from artifacts on this machine, never declared.</p>
            <div className="cards" style={{ marginBottom: 18 }}>
              {workspaces.map((w) => (
                <button className="card" key={w.name} onClick={() => openWorkspace(w, route.view)}>
                  <span>
                    <span className="kind">{KIND_LABEL[w.kind] ?? w.kind}</span><br />
                    <b>{w.title}</b>
                  </span>
                  <p>{w.decision}</p>
                  <Badge v={w.verification} />
                </button>
              ))}
            </div>
            {!viewer && <NewOrganization onCreated={async (name) => {
              setOrgFormOpen(false);
              const w = await refresh();
              const created = w.find((x) => x.name === name);
              // It can take a while. If you moved on, you stay where you are.
              if (created && ["workspaces", "short"].includes(whereNow().at)) openWorkspace(created);
            }} startOpen={orgFormOpen} />}
            {!viewer && <p className="note" style={{ marginTop: 16 }}>
              Want your own data in here? <a href="#setup" onClick={(e) => { e.preventDefault(); go({ at: "setup" }); }}>
              Open the setup wizard</a>.
            </p>}
          </>
        )}
        {hiddenHere && <p className="note">{TENANT_HIDDEN_REASON}</p>}
        {notHere && <p className="note">{WORKSPACE_ONLY_REASON}</p>}
        {ws && Active && (
          <Active key={ws.name}
                  onDeleted={async () => {
                    // The delete can end after you moved on, and then you stay where you are.
                    if (whereNow().ws === ws.name) go({ at: "workspaces" }, { replace: true });
                    await refresh();
                  }}
                  refresh={refresh} setView={openView} ws={ws} />
        )}
      </main>
    </>
  );
}
