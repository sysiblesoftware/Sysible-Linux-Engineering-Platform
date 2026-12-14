import React, { useState, useEffect } from 'react'
import { ViewBoundary } from './ViewBoundary.jsx'
import { api, setToken, setRole, isSuperuser, getTheme, applyTheme, apiUrl, setTenancy } from './api.js'
import { Field, useErr } from './ui.jsx'
import Logo from './Logo.jsx'
import Organizations from './views/Organizations.jsx'
import Projects from './views/Projects.jsx'
import Ide from './views/Ide.jsx'
import Inventories from './views/Inventories.jsx'
import Controllers from './views/Controllers.jsx'
import Credentials from './views/Credentials.jsx'
import JumpHosts from './views/JumpHosts.jsx'
import Hypervisors from './views/Hypervisors.jsx'
import Secrets from './views/Secrets.jsx'
import Users from './views/Users.jsx'
import Infrastructure from './views/Infrastructure.jsx'
import { InfraActions } from './views/InfraActions.jsx'
import Schedules from './views/Schedules.jsx'
import Activity from './views/Activity.jsx'
import HealthBanner from './components/HealthBanner.jsx'
import Runs, { RunLog } from './views/Runs.jsx'
import Pipelines from './views/Pipelines.jsx'
import Templates from './views/Templates.jsx'
import Notifications from './views/Notifications.jsx'

// Left-rail navigation — same shape as the Sysible Controller console.
// `su: true` items are shown only to superusers.
// Fifteen items in one flat run asked the reader to hold the whole list in
// mind to find anything. They fall into four jobs and always did: WHAT you
// manage, HOW runs reach it, WHAT you run, and oversight. `group` is the
// heading an item sits under; the first needs none.
const NAV = [
  { key: 'projects', label: 'Projects', icon: 'folder' },
  { key: 'inventories', label: 'Inventories', icon: 'server' },
  { key: 'infra', label: 'Infrastructure', icon: 'cloud' },
  { key: 'controllers', label: 'Controllers', icon: 'link', group: 'Reach' },
  { key: 'credentials', label: 'Credentials', icon: 'key' },
  { key: 'jumphosts', label: 'Jump Hosts', icon: 'jump' },
  { key: 'hypervisors', label: 'Hypervisors', icon: 'hypervisor' },
  { key: 'vault', label: 'Secrets', icon: 'lock' },
  { key: 'templates', label: 'Job Templates', icon: 'template', group: 'Run' },
  { key: 'runs', label: 'Runs', icon: 'play' },
  { key: 'pipelines', label: 'Pipelines', icon: 'pipeline' },
  { key: 'schedules', label: 'Schedules', icon: 'clock' },
  { key: 'notifications', label: 'Notifications', icon: 'bell' },
  { key: 'organizations', label: 'Organizations', icon: 'org', su: true, group: 'Oversee' },
  { key: 'activity', label: 'Activity', icon: 'activity', su: true },
  { key: 'users', label: 'Users', icon: 'users', su: true },
]

// A heading only when something under it survived the role filter: the whole
// Oversee group is superuser-only, and a heading over nothing is worse than
// no heading.
function withHeadings(items) {
  const out = []
  let shown = null
  for (const n of items) {
    if (n.group && n.group !== shown) { out.push({ heading: n.group }); shown = n.group }
    out.push(n)
  }
  return out
}

// The nav keys that are a real place to be. A ?view= naming anything else is
// ignored rather than rendering an empty shell.
const VIEW_KEYS = new Set(NAV.map((n) => n.key))

// WHY THE VIEW LIVES IN THE URL. It used to be useState alone, so every view
// but Projects was unreachable by address: no bookmark, no new tab, no back
// button, and -- the reason this was noticed -- no way for SLOP's
// Administration to link to SLEP's Organizations or Users the way it already
// linked into the Controller's Settings. The console was a place you could
// only arrive at the front door of.
function viewFromSearch() {
  try {
    const v = new URLSearchParams(window.location.search).get('view')
    if (v && VIEW_KEYS.has(v)) return v
  } catch { /* a URL we cannot parse is not a view */ }
  return 'projects'
}

function hrefForView(key) { return '?view=' + (key || 'projects') }

// replaceState, not pushState: the rail is not history. Clicking five sections
// should leave Back meaning "where I was before this console", not five steps
// of rail-clicking to walk out through.
function setSearchView(v) {
  try {
    const url = new URL(window.location.href)
    if (v && v !== 'projects') url.searchParams.set('view', v)
    else url.searchParams.delete('view')
    window.history.replaceState(null, '', url.toString())
  } catch { /* an address bar we cannot write is not worth failing over */ }
}

// Feather-style line icons (inline SVG paths), matching the Controller's set.
const ICONS = {
  folder: <path d="M3 7a2 2 0 0 1 2-2h3.5l2 2H19a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z" />,
  server: <><rect x="3" y="4" width="18" height="6" rx="1.5" /><rect x="3" y="14" width="18" height="6" rx="1.5" /><line x1="7" y1="7" x2="7.01" y2="7" /><line x1="7" y1="17" x2="7.01" y2="17" /></>,
  link: <><path d="M9 15l6-6" /><path d="M11.5 6.5l1-1a4 4 0 0 1 6 6l-1 1" /><path d="M12.5 17.5l-1 1a4 4 0 0 1-6-6l1-1" /></>,
  key: <><circle cx="8" cy="15" r="4" /><path d="M10.8 12.2 20 3M17 6l2 2M14 9l2 2" /></>,
  lock: <><rect x="4" y="11" width="16" height="10" rx="2" /><path d="M8 11V7a4 4 0 0 1 8 0v4" /></>,
  play: <path d="M7 5l12 7-12 7z" />,
  pipeline: <><circle cx="5" cy="12" r="2.5" /><circle cx="19" cy="12" r="2.5" /><path d="M7.5 12h9" /></>,
  users: <><path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2" /><circle cx="9" cy="7" r="4" /><path d="M22 21v-2a4 4 0 0 0-3-3.87M16 3.13a4 4 0 0 1 0 7.75" /></>,
  clock: <><circle cx="12" cy="12" r="9" /><path d="M12 7v5l3 2" /></>,
  activity: <path d="M3 12h4l3 8 4-16 3 8h4" />,
  template: <><rect x="3" y="4" width="18" height="16" rx="2" /><path d="M3 9h18" /><path d="M8 13h8M8 16h5" /></>,
  bell: <><path d="M18 9a6 6 0 1 0-12 0c0 6-2 7-2 7h16s-2-1-2-7" /><path d="M10.5 20a2 2 0 0 0 3 0" /></>,
  cloud: <path d="M6.5 19a4.5 4.5 0 0 1-.5-8.97 6 6 0 0 1 11.64-1.36A4 4 0 0 1 17.5 19z" />,
  jump: <><circle cx="5" cy="18" r="2" /><circle cx="19" cy="18" r="2" /><path d="M5 16V9a3 3 0 0 1 3-3h8a3 3 0 0 1 3 3v7" /><path d="M12 6V3M9 5l3-2 3 2" /></>,
  hypervisor: <><rect x="3" y="4" width="18" height="16" rx="2" /><rect x="6.5" y="7.5" width="4.5" height="3.5" rx="1" /><rect x="13" y="7.5" width="4.5" height="3.5" rx="1" /><rect x="6.5" y="13.5" width="4.5" height="3.5" rx="1" /><line x1="13" y1="15.25" x2="17.5" y2="15.25" /></>,
  org: <><rect x="4" y="3" width="7" height="18" rx="1" /><rect x="13" y="8" width="7" height="13" rx="1" /><line x1="7" y1="7" x2="7.01" y2="7" /><line x1="7" y1="11" x2="7.01" y2="11" /><line x1="16" y1="12" x2="16.01" y2="12" /></>,
}

function NavIcon({ name }) {
  return (
    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor"
      strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">{ICONS[name]}</svg>
  )
}

export default function App() {
  const [ready, setReady] = useState(false)
  const [needSetup, setNeedSetup] = useState(false)
  const [sso, setSso] = useState(false)
  const [authed, setAuthed] = useState(false)
  const [username, setUsername] = useState('')
  const [roleName, setRoleName] = useState('')
  const [view, setView] = useState(viewFromSearch)
  const [project, setProject] = useState(null)
  const [runId, setRunId] = useState(null)
  const [infraBump, setInfraBump] = useState(0)   // bump → the IDE's infra bar refetches (e.g. after "Build Infrastructure")
  const [theme, setTheme] = useState(getTheme())
  useEffect(() => { applyTheme(theme) }, [theme])

  useEffect(() => {
    const onLogout = () => setAuthed(false)
    window.addEventListener('slep-logout', onLogout)
    ;(async () => {
      // Are we already signed in? Probe /me UNCONDITIONALLY — this must run even
      // with no local token, so a gateway-asserted SSO identity (SLOP front door,
      // no SLEP bearer) signs us in. A stored bearer token, if any, is attached by
      // api(). On success we're in; a 401 just falls through to setup/login.
      try {
        const me = await api('me')
        setUsername(me.username); setRole(me.role); setRoleName(me.role)
        setTenancy(me.tenancy || ''); setAuthed(true); setReady(true); return
      } catch { /* not signed in yet — decide between first-run setup and login */ }
      try {
        const h = await fetch(apiUrl('/api/health')).then((r) => r.json())
        // Which kind of "not signed in" is this? Under SLOP SSO, SLEP has no
        // login and no first-run setup of its own — both answer 403 — so a form
        // here strands the operator on a screen whose every answer is refused.
        // It used to be worse than that: SLEP provisioned no local row for an
        // SSO user, so admins stayed 0 and this offered "Create the first
        // administrator" to whoever opened the page, and it worked.
        if (h.sso) setSso(true)
        else if (h.admins === 0) setNeedSetup(true)
      } catch { /* ignore — fall through to the login screen */ }
      setReady(true)
    })()
    return () => window.removeEventListener('slep-logout', onLogout)
  }, [])

  // WHICH SLEP IS THIS, RUNNING WHAT. Two questions that had no answer on any
  // screen, and both cost an evening: a fix that had shipped four days earlier was
  // reported missing (nothing could tell a stale image from a current one), and a
  // Terraform apply quoted real line numbers out of a main.tf while the container
  // being inspected had an empty projects directory -- two SLEPs, and neither said
  // so. The chip answers the first at a glance and the second on hover.
  //
  // ABOVE THE EARLY RETURNS, and that is not tidiness. These two hooks sat BELOW
  // them. The first render returns "Loading..." before reaching here, so they do
  // not run; the moment /me resolves and `ready` and `authed` flip, execution
  // carries past those returns and two hooks appear that were not there before.
  // React calls that "Rendered more hooks than during the previous render"
  // (error #310) and unmounts the WHOLE tree -- an empty root, a background and
  // nothing else, with nothing in any server log, on every deployment, standalone
  // and integrated alike. It needs a HEALTHY backend to fire, because the early
  // returns have to stop firing first, so it looks least like a frontend fault
  // exactly when it is one.
  const [build, setBuild] = useState(null)
  useEffect(() => { api('version').then(setBuild).catch(() => setBuild({ unreachable: true })) }, [])

  if (!ready) return <div className="center muted">Loading…</div>
  if (!authed && sso) return <SsoSignIn />
  if (!authed) return <Auth needSetup={needSetup} onAuthed={(u, r) => { setNeedSetup(false); setUsername(u); setRoleName(r); setAuthed(true) }} />

  const go = (v) => { setView(v); setProject(null); setRunId(null); setSearchView(v) }
  const atNav = (k) => view === k && !project && runId == null
  const initials = (username || 'AD').slice(0, 2).toUpperCase()

  return (
    <div className="shell">
      <aside className="rail">
        <div className="rail-brand">
          <Logo size={34} />
          <div className="name">Sysible Linux<br />Engineering Platform</div>
        </div>
        <nav className="rail-nav">
          {withHeadings(NAV.filter((n) => !n.su || roleName === 'superuser')).map((n) => (
            n.heading ? (
              <div key={'h-' + n.heading} className="rail-group">{n.heading}</div>
            ) : (
            <a key={n.key} href={hrefForView(n.key)}
               className={'rail-item' + (atNav(n.key) ? ' active' : '')}
               aria-current={atNav(n.key) ? 'page' : undefined}
               onClick={(e) => {
                 // Plain click navigates in place; ctrl/cmd/middle-click and
                 // "open in new tab" are left to the browser, which is the
                 // whole point of this being a link.
                 if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) return
                 e.preventDefault(); go(n.key)
               }}>
              <NavIcon name={n.icon} /> {n.label}
            </a>
            )
          ))}
        </nav>
        <div className="rail-foot">
          <div className="ce-badge">Community Edition</div>
          <BuildChip build={build} />
          <div className="account">
            <span className="avatar">{initials}</span>
            <div style={{ lineHeight: 1.2 }}>{username || 'admin'}<br /><span className="faint" style={{ fontSize: 12 }}>{roleName || 'operator'}</span></div>
          </div>
          <div className="row" style={{ gap: 8 }}>
            <button className="ghost sm" style={{ flex: 1 }} title="Toggle light / dark"
              onClick={() => setTheme((t) => (t === 'light' ? 'dark' : 'light'))}>{theme === 'light' ? '☾ Dark' : '☀ Light'}</button>
            <button className="ghost sm" style={{ flex: 1 }} onClick={async () => { try { await api('logout', { method: 'POST' }) } catch {} setToken(''); setRole(''); setAuthed(false) }}>Sign out</button>
          </div>
        </div>
      </aside>
      <main className="view">
        {runId == null && !project && <HealthBanner />}
        {/* Keyed so navigating away clears a crash: an error panel that outlived
            the view it belonged to would read as the whole console being broken,
            which is the thing this exists to stop. */}
        <ViewBoundary key={runId != null ? `run:${runId}` : project ? `project:${project.id}` : `view:${view}`}
                      label={runId != null ? `run #${runId}` : project ? `project ${project.name}` : view}>
        {runId != null ? <RunLog runId={runId} onBack={() => setRunId(null)} onOpenRun={setRunId}
          backLabel={project ? project.name : (NAV.find((n) => n.key === view)?.label || 'Runs')} />
          : project ? <><InfraActions project={project} refreshKey={infraBump} onOpenRun={setRunId} onOpenProject={setProject} /><Ide project={project} theme={theme} onBack={() => setProject(null)} onRun={(id) => setRunId(id)} onInfraChanged={() => setInfraBump((n) => n + 1)} /></>
            : view === 'organizations' ? <Organizations />
            : view === 'projects' ? <Projects onOpen={setProject} onOpenRun={setRunId} />
              : view === 'inventories' ? <Inventories />
                : view === 'hypervisors' ? <Hypervisors />
                : view === 'infra' ? <Infrastructure onOpenProject={setProject} />
                : view === 'pipelines' ? <Pipelines onOpenRun={setRunId} />
                : view === 'templates' ? <Templates onOpenRun={setRunId} />
                : view === 'notifications' ? <Notifications />
                : view === 'controllers' ? <Controllers />
                  : view === 'credentials' ? <Credentials />
                    : view === 'jumphosts' ? <JumpHosts />
                    : view === 'vault' ? <Secrets />
                      : view === 'schedules' ? <Schedules />
                        : view === 'activity' ? <Activity />
                          : view === 'users' ? <Users />
                            : <Runs onOpen={setRunId} />}
        </ViewBoundary>
      </main>
    </div>
  )
}


// The build + instance chip. Deliberately small and quiet -- it is chrome -- but
// its title carries the facts an operator needs when two instances disagree:
// which data directory this console is really using and how many projects are in
// it. "Restart needed" means someone pulled in the running directory and never
// restarted, so the code on disk is not the code executing.
function BuildChip({ build }) {
  if (!build) return null
  if (build.unreachable) {
    return <div className="build-chip" title="Could not read this instance's build.">build unknown</div>
  }
  const label = build.rev ? `build ${build.rev}`
    : build.commit_short ? `source ${build.commit_short}${build.dirty ? '+' : ''}`
    : 'version unknown'
  const lines = [
    build.rev ? `Built from ${build.rev}` : null,
    build.commit_short ? `Checkout ${build.commit_short}${build.branch ? ` on ${build.branch}` : ''}${build.dirty ? ' (uncommitted changes)' : ''}` : null,
    !build.rev && !build.commit_short ? 'This image was built without a revision, so it cannot say which commit it is running.' : null,
    build.data_dir ? `Data ${build.data_dir}` : null,
    build.projects != null ? `${build.projects} project${build.projects === 1 ? '' : 's'}` : null,
    build.host ? `Host ${build.host} (pid ${build.pid})` : null,
    build.restart_needed ? 'The code on disk has moved since this process started — it was pulled here but never restarted.' : null,
  ].filter(Boolean)
  return (
    <div className={'build-chip' + (build.restart_needed ? ' stale' : '')} title={lines.join('\n')}>
      {build.restart_needed ? '\u25B2 ' : ''}{label}
    </div>
  )
}


function SsoSignIn() {
  // Accounts live in SLOP Administration; this instance has no login of its own.
  // The link goes to the platform sign-in, which comes back here once signed in.
  const next = encodeURIComponent(window.location.pathname + window.location.search)
  return (
    <div className="center">
      <div className="card col" style={{ width: 'min(420px,92vw)' }}>
        <div className="brand" style={{ gap: 12 }}>
          <Logo size={40} />
          <div className="col" style={{ gap: 2 }}>
            <div style={{ fontSize: 17, lineHeight: 1.15 }}>Sysible Linux<br />Engineering Platform</div>
          </div>
        </div>
        <div className="muted">Sign in at the Sysible Linux Operations Platform</div>
        <div className="faint" style={{ fontSize: 13, lineHeight: 1.45 }}>
          This console has no separate sign-in — accounts are managed in SLOP
          Administration. If you are already signed in there, your session may
          have expired.
        </div>
        <a className="primary" style={{ textAlign: 'center', textDecoration: 'none' }}
           href={`/login?next=${next}`}>Go to sign in</a>
      </div>
    </div>
  )
}


function Auth({ needSetup, onAuthed }) {
  const [u, setU] = useState('')
  const [p, setP] = useState('')
  const { err, wrap, node } = useErr()
  const submit = () => wrap(async () => {
    if (needSetup && p.length < 10) throw new Error('Password must be at least 10 characters.')
    const path = needSetup ? 'setup' : 'login'
    const d = await api(path, { method: 'POST', json: { username: u, password: p } })
    setToken(d.token); setRole(d.role); onAuthed(d.username || u, d.role)
  })
  return (
    <div className="center">
      <div className="card col" style={{ width: 'min(380px,92vw)' }}>
        <div className="brand" style={{ gap: 12 }}>
          <Logo size={40} />
          <div className="col" style={{ gap: 2 }}>
            <div style={{ fontSize: 17, lineHeight: 1.15 }}>Sysible Linux<br />Engineering Platform</div>
          </div>
        </div>
        <div className="muted">{needSetup ? 'Create the first administrator' : 'Sign in'}</div>
        <Field label="Username"><input value={u} autoComplete="username" onChange={(e) => setU(e.target.value)} /></Field>
        <Field label="Password"><input type="password" value={p} autoComplete={needSetup ? 'new-password' : 'current-password'}
          onChange={(e) => setP(e.target.value)} onKeyDown={(e) => e.key === 'Enter' && submit()} /></Field>
        {node}
        <button className="primary" onClick={submit}>{needSetup ? 'Create admin' : 'Sign in'}</button>
      </div>
    </div>
  )
}
