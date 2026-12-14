import React, { useEffect, useRef, useState } from 'react'
import { api, tail } from '../api.js'
import { Field, Modal, useErr, CopyButton } from '../ui.jsx'

export default function Inventories() {
  const [invs, setInvs] = useState([])
  const [selected, setSelected] = useState(null)   // inventory id being drilled into
  const [newOpen, setNewOpen] = useState(false)
  const [collapsed, setCollapsed] = useState({})   // {env: true} → group hidden
  const load = () => api('inventories').then((d) => setInvs(d.inventories))
  useEffect(() => { load() }, [])

  const sel = invs.find((i) => i.id === selected)
  if (sel) return <InventoryDetail inv={sel} onBack={() => { setSelected(null); load() }} onChanged={load} />

  // Nest inventories under their environment (dev / staging / prod / …). Untagged
  // ones fall under "Unassigned". Groups sort with the common envs first, then
  // alphabetically; a lone Unassigned group renders flat (no header noise).
  const ORDER = ['dev', 'development', 'test', 'testing', 'stage', 'staging', 'qa', 'uat', 'prod', 'production']
  const rank = (e) => { const i = ORDER.indexOf((e || '').toLowerCase()); return i < 0 ? 500 : i }
  const groups = {}
  for (const inv of invs) { const k = (inv.environment || '').trim() || 'Unassigned'; (groups[k] || (groups[k] = [])).push(inv) }
  const envs = Object.keys(groups).sort((a, b) => (rank(a) - rank(b)) || a.localeCompare(b))
  const flat = envs.length === 1 && envs[0] === 'Unassigned'

  const del = async (inv) => { if (confirm('Delete inventory ' + inv.name + '?')) { await api('inventories/' + inv.id, { method: 'DELETE' }); load() } }
  const Row = ({ inv }) => (
    <tr>
      <td><a onClick={() => setSelected(inv.id)}>{inv.name}</a></td>
      <td><span className="pill">{inv.source}</span></td>
      <td className="mono muted">{inv.bastion || '—'}</td>
      <td className="row">
        <button className="ghost sm" onClick={() => setSelected(inv.id)}>Open →</button>
        <button className="danger ghost sm" onClick={() => del(inv)}>Delete</button>
      </td>
    </tr>
  )

  return (
    <>
      <div className="row" style={{ marginBottom: 12 }}>
        <h2 style={{ margin: 0 }}>Inventories</h2>
        <div className="spacer" />
        <button className="primary" onClick={() => setNewOpen(true)}>+ New inventory</button>
      </div>
      {invs.length === 0 ? <div className="muted">No inventories. Create one, then add hosts or import from a Sysible Controller.</div> : (
        <table>
          <thead><tr><th>Name</th><th>Source</th><th>Jump host</th><th></th></tr></thead>
          <tbody>
            {flat
              ? groups.Unassigned.map((inv) => <Row key={inv.id} inv={inv} />)
              : envs.map((env) => (
                <React.Fragment key={env}>
                  <tr className="env-head" onClick={() => setCollapsed((c) => ({ ...c, [env]: !c[env] }))}>
                    <td colSpan={4}>
                      <span className="env-caret">{collapsed[env] ? '▶' : '▼'}</span>
                      {env === 'Unassigned' ? <span className="faint">Unassigned</span> : env}
                      <span className="env-count">{groups[env].length}</span>
                    </td>
                  </tr>
                  {!collapsed[env] && groups[env].map((inv) => <Row key={inv.id} inv={inv} />)}
                </React.Fragment>
              ))}
          </tbody>
        </table>
      )}
      {newOpen && <NewInventory onClose={() => setNewOpen(false)} onDone={() => { setNewOpen(false); load() }} />}
    </>
  )
}

function InventoryDetail({ inv, onBack, onChanged }) {
  const [hosts, setHosts] = useState([])
  const [modal, setModal] = useState(null)
  const load = () => api(`inventories/${inv.id}/hosts`).then((d) => setHosts(d.hosts))
  useEffect(() => { load() }, [inv.id])
  return (
    <div className="col">
      <div className="row" style={{ marginBottom: 6 }}>
        <button className="ghost sm" onClick={onBack}>← Inventories</button>
      </div>
      <div className="card col">
      <div className="row">
        <b>{inv.name}</b><span className="pill">{inv.source}</span><span className="muted">{hosts.length} host(s)</span>
        {/* U+25A3, Geometric Shapes (Unicode 1.1), like the stage icons. This was
            U+1F5BF BLACK FOLDER -- Misc Symbols and Pictographs, Unicode 7.0, and
            carried by almost no UI font, so it drew as a tofu box next to the
            environment name: "Malformed glyph here". Second time a late-Unicode
            pictograph has shipped; the first was U+23FB on the Ansible stage. */}
        {inv.environment && <span className="pill" title="Environment">▣ {inv.environment}</span>}
        {inv.bastion && <span className="pill" title="Runs tunnel through this SSH jump host">⤳ {inv.bastion}</span>}
        <div className="spacer" />
        {/* NO HYPERVISOR WORK IN AN INVENTORY. "Prepare jump host" and
            "Distribute SSH key" used to sit here, between Settings and + Host --
            both of them installing SLEP's managed key on machines, which is
            hypervisor-shaped work this screen is the wrong place for.

            Asked for as "the hypervisor buttons aren't really needed in
            inventory anymore". They are not: a saved hypervisor is prepared from
            Hypervisors -> Make this a hypervisor, which installs the key, grants
            libvirt access to the accounts that need it and defines the pool and
            network; and the key goes onto VMs SLEP builds by itself, baked into
            their cloud-init. What was left here was a second, thinner way to do
            the same thing from a list of hosts that are not necessarily
            hypervisors at all.

            An inventory keeps what IS an inventory's job: its settings, where
            its hosts come from, whether they answer, and adding or removing
            them. The modals and their endpoints are untouched -- this is a
            toolbar that got long, not a feature being retired. */}
        <button className="ghost sm" title="Environment & jump host" onClick={() => setModal('bastion')}>Settings</button>
        <button className="ghost sm" onClick={() => setModal('import')}>Import from Controller</button>
        <button className="ghost sm" disabled={hosts.length === 0}
          title="Check SSH reachability of these hosts" onClick={() => setModal('test')}>◉ Test connection</button>
        <button className="ghost sm" title="ansible_python_interpreter and friends, per group"
          onClick={() => setModal('groupvars')}>Group variables</button>
        <button className="ghost sm" onClick={() => setModal('host')}>+ Host</button>
        <button className="danger ghost sm" onClick={async () => { if (confirm('Delete inventory ' + inv.name + '?')) { await api('inventories/' + inv.id, { method: 'DELETE' }); onChanged() } }}>Delete</button>
      </div>
      {hosts.length > 0 && (
        <table>
          <thead><tr><th>Name</th><th>Address</th><th>Groups</th><th>Vars</th><th>Source</th><th></th></tr></thead>
          <tbody>
            {hosts.map((h) => (
              <tr key={h.id}>
                <td>{h.name}</td><td className="muted">{h.address}</td>
                {/* EDITABLE, because an inventory's groups are the whole point of
                    one. "I should also be able to add inventory groups like I
                    would in a regular inventory file in ansible [suse] etc" --
                    and the renderer always could: it splits this on commas and
                    writes a section per group. What was missing was any way to
                    CHANGE a host after it existed; the API had add and delete and
                    nothing between, so a built VM kept the single environment tag
                    it was created with. The server sanitises each name with the
                    same function the renderer uses, so what is saved is exactly
                    what appears between the brackets. */}
                <td><GroupsCell host={h} onSaved={load} /></td>
                {/* Host variables, editable. hosts.variables and the renderer
                    that writes them onto the host's inventory line both predate
                    this -- the gap was that nothing could PUT anything there
                    after the host existed. So SLEP's own advice for an old
                    interpreter ("set this host variable on the host in its
                    inventory") named a step the product did not offer, which is
                    what "ansible interpreters can't be put into single ansible
                    playbook runs on slep" reported. For a value true of a whole
                    group, use Group variables instead of filling this in once
                    per row. */}
                <td><VarsCell host={h} onSaved={load} /></td>
                <td className="muted">{h.source}</td>
                <td><button className="danger ghost sm" onClick={async () => { await api('hosts/' + h.id, { method: 'DELETE' }); load() }}>✕</button></td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {modal === 'groupvars' && <GroupVars inv={inv} hosts={hosts} onClose={() => setModal(null)} />}
      {modal === 'host' && <AddHost inv={inv} onClose={() => setModal(null)} onDone={() => { setModal(null); load(); onChanged() }} />}
      {modal === 'import' && <ImportController inv={inv} onClose={() => setModal(null)} onDone={() => { setModal(null); load(); onChanged() }} />}
      {modal === 'bastion' && <SetBastion inv={inv} onClose={() => setModal(null)} onDone={() => { setModal(null); onChanged() }} />}
      {modal === 'keydist' && <DistributeKey inv={inv} hosts={hosts} onClose={() => setModal(null)} />}
      {modal === 'test' && <TestConnection inv={inv} hosts={hosts} onClose={() => setModal(null)} />}
      {modal === 'bastionprep' && <PrepareBastion inv={inv} onClose={() => setModal(null)} />}
      </div>
    </div>
  )
}

// Common environments offered as quick picks (still free-text so any label works).
const ENV_SUGGESTIONS = ['dev', 'staging', 'qa', 'prod']

function NewInventory({ onClose, onDone }) {
  const [name, setName] = useState('')
  const [bastion, setBastion] = useState('')
  const [environment, setEnvironment] = useState('')
  const { wrap, node } = useErr()
  return (
    <Modal title="New inventory" onClose={onClose}>
      <Field label="Name"><input value={name} onChange={(e) => setName(e.target.value)} autoFocus placeholder="e.g. web-tier" /></Field>
      <Field label="Environment (groups it in the list — dev / staging / prod / …)">
        <input value={environment} list="env-suggestions" onChange={(e) => setEnvironment(e.target.value)} placeholder="dev" />
        <datalist id="env-suggestions">{ENV_SUGGESTIONS.map((e) => <option key={e} value={e} />)}</datalist>
      </Field>
      <Field label="SSH jump host / bastion (optional)"><input value={bastion} onChange={(e) => setBastion(e.target.value)} placeholder="user@198.51.100.10  — reach hosts through this box" /></Field>
      <div className="muted">Set the jump host when hosts aren’t directly reachable (e.g. VMs on a hypervisor’s internal network). Runs tunnel SSH through it (ProxyJump).</div>
      {node}
      <button className="primary" onClick={() => wrap(async () => { await api('inventories', { method: 'POST', json: { name, bastion, environment } }); onDone() })}>Create</button>
    </Modal>
  )
}

function SetBastion({ inv, onClose, onDone }) {
  const [bastion, setBastion] = useState(inv.bastion || '')
  const [environment, setEnvironment] = useState(inv.environment || '')
  const { wrap, node } = useErr()
  return (
    <Modal title={`Settings — ${inv.name}`} onClose={onClose}>
      <Field label="Environment (groups it in the list)">
        <input value={environment} list="env-suggestions" onChange={(e) => setEnvironment(e.target.value)} autoFocus placeholder="dev / staging / prod" />
        <datalist id="env-suggestions">{ENV_SUGGESTIONS.map((e) => <option key={e} value={e} />)}</datalist>
      </Field>
      <div className="muted" style={{ margin: '4px 0' }}>SSH bastion to reach this inventory’s hosts through (ProxyJump). Leave empty for direct connections.</div>
      <Field label="Jump host"><input value={bastion} onChange={(e) => setBastion(e.target.value)} placeholder="user@198.51.100.10" /></Field>
      {node}
      <button className="primary" onClick={() => wrap(async () => { await api('inventories/' + inv.id, { method: 'PATCH', json: { bastion, environment } }); onDone() })}>Save</button>
    </Modal>
  )
}

function AddHost({ inv, onClose, onDone }) {
  const [name, setName] = useState(''); const [address, setAddress] = useState(''); const [groups, setGroups] = useState('')
  const { wrap, node } = useErr()
  return (
    <Modal title="Add host" onClose={onClose}>
      <Field label="Name"><input value={name} onChange={(e) => setName(e.target.value)} autoFocus /></Field>
      <Field label="Address / IP"><input value={address} onChange={(e) => setAddress(e.target.value)} /></Field>
      <Field label="Groups (comma-separated)"><input value={groups} onChange={(e) => setGroups(e.target.value)} /></Field>
      {node}
      <button className="primary" onClick={() => wrap(async () => { await api(`inventories/${inv.id}/hosts`, { method: 'POST', json: { name, address, groups } }); onDone() })}>Add</button>
    </Modal>
  )
}

// Polls a job's log endpoint and accumulates it, stopping when the server reports
// the job is no longer running (X-Run-Status). Shared by the SSH action modals.
function useLogStream() {
  const [log, setLog] = useState('')
  const [running, setRunning] = useState(false)
  const timer = useRef(null)
  useEffect(() => () => { if (timer.current) clearInterval(timer.current) }, [])
  const run = async (startFn, logPath) => {
    setLog(''); setRunning(true)
    await startFn()
    let off = 0
    const stop = () => { clearInterval(timer.current); timer.current = null; setRunning(false) }
    const tick = async () => {
      // tail() throws on an expired session (see api.js). Without stopping here
      // the interval keeps firing and rejecting until the page reloads.
      let chunk
      try {
        chunk = await tail(`${logPath}?offset=${off}`)
      } catch (e) {
        setLog((l) => l + '\n' + (e.message || 'the log stream stopped')); stop(); return
      }
      const { text, next, status } = chunk
      if (text) { off = next; setLog((l) => l + text) }
      if (status !== 'running') stop()
    }
    timer.current = setInterval(tick, 900); tick()
  }
  return { log, running, run }
}

// Render a streamed SSH-action log as a readable report: bold section headers,
// green ✓ / red ✗ per-host rows (host in strong text, reason muted), dim
// progress and notes. Falls back to a placeholder when empty.
// Every JobLog gets a Copy, so the three panes that use it (test result, key
// distribution progress, per-host log) are all copyable from one change.
function JobLog({ text, empty }) {
  if (!text) return <div className="job-log empty">{empty}</div>
  const copyRow = (
    <div className="row" style={{ justifyContent: 'flex-end', marginBottom: 4 }}>
      <CopyButton text={() => text} label="Copy" title="Copy this output" />
    </div>
  )
  const rows = text.split('\n').map((raw, i) => {
    const t = raw.replace(/\s+$/, '')
    if (!t.trim()) return <div key={i} style={{ height: 6 }} />
    const bare = t.trim()
    if (/^==.*==$/.test(bare)) return <div key={i} className="jl-head">{bare.replace(/^=+\s*|\s*=+$/g, '')}</div>
    if (bare.startsWith('→')) return <div key={i} className="jl-prog">{bare.replace(/^→\s*/, '')}</div>
    if (bare.startsWith('--')) return <div key={i} className="jl-note">{bare.replace(/^--\s*/, '')}</div>
    if (bare.startsWith('Tip:') || bare.startsWith('!!')) return <div key={i} className="jl-tip">{bare.replace(/^!!\s*/, '')}</div>
    const ok = bare.includes('✓'), bad = bare.includes('✗')
    if (ok || bad) {
      const body = bare.replace(/^.*?[✓✗]\s*/, '')
      const m = body.match(/^(.*?)(?:\s+—\s+|:\s+)(.*)$/)
      const host = m ? m[1] : body, reason = m ? m[2] : ''
      return (
        <div key={i} className={ok ? 'jl-ok' : 'jl-bad'}>
          <span className="jl-ico">{ok ? '✓' : '✗'}</span>
          <b>{host}</b>{reason && <span className="jl-reason">— {reason}</span>}
        </div>
      )
    }
    return <div key={i} className="jl-line">{bare}</div>
  })
  return <>{copyRow}<div className="job-log">{rows}</div></>
}

// Test SSH reachability of the inventory's hosts with a chosen credential (or
// SLEP's managed key), through the jump host. Read-only — just a per-host verdict.
function TestConnection({ inv, hosts, onClose }) {
  const [creds, setCreds] = useState([])
  const [cid, setCid] = useState('')     // '' = SLEP managed key
  const [sel, setSel] = useState(() => new Set(hosts.map((h) => h.name)))
  const { log, running, run } = useLogStream()
  const { wrap, node } = useErr()

  useEffect(() => {
    api('credentials').then((d) => {
      setCreds(d.credentials)
      const managed = d.credentials.find((c) => c.name === 'SLEP managed key')
      if (managed) setCid(String(managed.id))
    }).catch(() => {})
  }, [])
  const toggle = (name) => setSel((s) => { const n = new Set(s); n.has(name) ? n.delete(name) : n.add(name); return n })

  const start = () => wrap(async () => {
    if (sel.size === 0) throw new Error('Select at least one host.')
    await run(() => api(`inventories/${inv.id}/test-connection`, { method: 'POST', json: {
      credential_id: cid ? Number(cid) : null, host_names: [...sel] } }), `inventories/${inv.id}/test-connection/log`)
  })

  return (
    <Modal title={`Test connection — ${inv.name}`} onClose={onClose} wide>
      <div className="muted">Checks whether SLEP can SSH to each host with the selected credential{inv.bastion ? ' (through the jump host)' : ''}. Nothing is changed on the hosts.</div>
      <div className="job-split">
        <div className="job-col">
          <Field label="Authenticate with">
            <select value={cid} onChange={(e) => setCid(e.target.value)}>
              <option value="">SLEP managed key</option>
              {creds.map((c) => <option key={c.id} value={c.id}>{c.name}{c.username ? ` (${c.username})` : ''}</option>)}
            </select>
          </Field>
          <div className="faint" style={{ fontSize: 12, margin: '4px 2px' }}>{sel.size} of {hosts.length} host(s) selected</div>
          <div style={{ maxHeight: '38vh', overflow: 'auto', border: '1px solid var(--line)', borderRadius: 8 }}>
            {hosts.map((h) => (
              <label key={h.id} className="row" style={{ gap: 10, padding: '5px 10px', borderBottom: '1px solid var(--line)', cursor: 'pointer' }}>
                <input type="checkbox" checked={sel.has(h.name)} onChange={() => toggle(h.name)} style={{ width: 'auto' }} />
                <b className="mono" style={{ fontSize: 12, minWidth: 130 }}>{h.name}</b>
                <span className="muted mono" style={{ fontSize: 12 }}>{h.address}</span>
              </label>
            ))}
          </div>
          {node}
          <div className="row" style={{ marginTop: 8 }}>
            <div className="spacer" />
            <button className="ghost" onClick={onClose}>Close</button>
            <button className="primary" disabled={running} onClick={start}>{running ? 'Testing…' : `Test ${sel.size} host(s)`}</button>
          </div>
        </div>
        <div className="job-col">
          <div className="pane-title">Result</div>
          <JobLog text={log} empty="The per-host result appears here when you test." />
        </div>
      </div>
    </Modal>
  )
}

// Install SLEP's key on the inventory's jump host itself, so the ProxyJump hop is
// key-based like the targets. Authenticates once with the bastion password.
function PrepareBastion({ inv, onClose }) {
  const [bastion, setBastion] = useState(inv.bastion || '')
  const [password, setPassword] = useState('')
  const { log, running, run } = useLogStream()
  const { wrap, node } = useErr()

  const start = () => wrap(async () => {
    if (!bastion.includes('@')) throw new Error('Jump host must be user@host.')
    if (!password) throw new Error('Enter the jump host password (used once).')
    await run(() => api(`inventories/${inv.id}/prepare-bastion`, { method: 'POST', json: {
      bastion: bastion.trim(), password } }), `inventories/${inv.id}/prepare-bastion/log`)
  })

  return (
    <Modal title={`Prepare jump host — ${inv.name}`} onClose={onClose} wide>
      <div className="muted">Installs SLEP’s key on the jump host so runs and key distribution hop through it with the key — not a password. The password is used once and never saved.</div>
      <div className="job-split">
        <div className="job-col">
          <Field label="Jump host (user@host)"><input value={bastion} onChange={(e) => setBastion(e.target.value)} placeholder="admin@198.51.100.10" autoFocus /></Field>
          <Field label="Jump host password (used once)"><input type="password" value={password} autoComplete="off" onChange={(e) => setPassword(e.target.value)} /></Field>
          {node}
          <div className="row" style={{ marginTop: 8 }}>
            <div className="spacer" />
            <button className="ghost" onClick={onClose}>Close</button>
            <button className="primary" disabled={running} onClick={start}>{running ? 'Preparing…' : 'Prepare jump host'}</button>
          </div>
        </div>
        <div className="job-col">
          <div className="pane-title">Progress</div>
          <JobLog text={log} empty="Progress appears here when you start." />
        </div>
      </div>
    </Modal>
  )
}

// Push SLEP's managed public key onto the inventory's hosts, authenticating once
// with the host password (through the jump host if set). On success SLEP creates
// a "SLEP managed key" credential so future runs are key-based — no stored
// password. Streams the per-host progress log live.
function DistributeKey({ inv, hosts, onClose }) {
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [bastion, setBastion] = useState(inv.bastion || '')
  const [sel, setSel] = useState(() => new Set(hosts.map((h) => h.name)))
  const [pubkey, setPubkey] = useState('')
  const [running, setRunning] = useState(false)
  const [log, setLog] = useState('')
  const timer = useRef(null)
  const { wrap, node } = useErr()

  useEffect(() => { api('keydist/public-key').then((d) => setPubkey(d.public_key || '')).catch(() => {}) }, [])
  useEffect(() => () => { if (timer.current) clearInterval(timer.current) }, [])

  const toggle = (name) => setSel((s) => { const n = new Set(s); n.has(name) ? n.delete(name) : n.add(name); return n })

  const poll = () => {
    let off = 0
    const stop = () => { clearInterval(timer.current); timer.current = null; setRunning(false) }
    const tick = async () => {
      let chunk
      try {
        chunk = await tail(`inventories/${inv.id}/distribute-key/log?offset=${off}`)
      } catch (e) {
        setLog((l) => l + '\n' + (e.message || 'the log stream stopped')); stop(); return
      }
      const { text, next, status } = chunk
      if (text) { off = next; setLog((l) => l + text) }
      if (status !== 'running') stop()
    }
    timer.current = setInterval(tick, 900); tick()
  }

  const start = () => wrap(async () => {
    if (!username.trim()) throw new Error('Enter the SSH username for these hosts.')
    if (!password) throw new Error('Enter the host password (used once to install the key).')
    if (sel.size === 0) throw new Error('Select at least one host.')
    setLog(''); setRunning(true)
    await api(`inventories/${inv.id}/distribute-key`, { method: 'POST', json: {
      username: username.trim(), password, bastion: bastion.trim(), host_names: [...sel] } })
    poll()
  })

  return (
    <Modal title={`Distribute SSH key — ${inv.name}`} onClose={onClose} wide>
      <div className="muted">SLEP installs its own key on the selected hosts, authenticating once with the password below (through the jump host if set). After that, runs use the key — no stored password. The password is used for this action only; it is never saved.</div>
      <div className="job-split">
        <div className="job-col">
          {pubkey && <div className="mono faint" style={{ fontSize: 11, wordBreak: 'break-all', marginBottom: 6 }}>{pubkey}</div>}
          <div className="row" style={{ gap: 10 }}>
            <Field label="SSH username"><input value={username} autoComplete="off" onChange={(e) => setUsername(e.target.value)} placeholder="e.g. admin" autoFocus /></Field>
            <Field label="Host password (used once)"><input type="password" value={password} autoComplete="off" onChange={(e) => setPassword(e.target.value)} /></Field>
          </div>
          <Field label="Jump host (optional)"><input value={bastion} onChange={(e) => setBastion(e.target.value)} placeholder="user@198.51.100.10" /></Field>
          <div className="faint" style={{ fontSize: 12, margin: '4px 2px' }}>{sel.size} of {hosts.length} host(s) selected</div>
          <div style={{ maxHeight: '34vh', overflow: 'auto', border: '1px solid var(--line)', borderRadius: 8 }}>
            {hosts.map((h) => (
              <label key={h.id} className="row" style={{ gap: 10, padding: '5px 10px', borderBottom: '1px solid var(--line)', cursor: 'pointer' }}>
                <input type="checkbox" checked={sel.has(h.name)} onChange={() => toggle(h.name)} style={{ width: 'auto' }} />
                <b className="mono" style={{ fontSize: 12, minWidth: 130 }}>{h.name}</b>
                <span className="muted mono" style={{ fontSize: 12 }}>{h.address}</span>
              </label>
            ))}
          </div>
          {node}
          <div className="row" style={{ marginTop: 8 }}>
            <div className="spacer" />
            <button className="ghost" onClick={onClose}>{running ? 'Close (keeps running)' : 'Close'}</button>
            <button className="primary" disabled={running} onClick={start}>{running ? 'Distributing…' : `Install key on ${sel.size} host(s)`}</button>
          </div>
        </div>
        <div className="job-col">
          <div className="pane-title">Progress</div>
          <JobLog text={log} empty="The per-host log appears here when you start." />
        </div>
      </div>
    </Modal>
  )
}

function ImportController({ inv, onClose, onDone }) {
  const [controllers, setControllers] = useState(null)   // null = loading
  const [cid, setCid] = useState('')
  const [busy, setBusy] = useState(false)
  const { wrap, node } = useErr()
  useEffect(() => { api('controllers').then((d) => { setControllers(d.controllers); if (d.controllers[0]) setCid(String(d.controllers[0].id)) }) }, [])

  return (
    <Modal title="Import hosts from a Sysible Controller" onClose={onClose}>
      <div className="muted">Pulls the Controller’s agent + SSH hosts into this inventory. Re-importing refreshes, never duplicates.</div>
      {controllers === null ? <div className="muted">Loading connected Controllers…</div>
        : controllers.length === 0
          ? <div className="muted">No Controllers connected yet. Go to the <b>Controllers</b> tab and <b>Connect to Controller</b> first — then import from here.</div>
          : (
            <>
              <Field label="Controller">
                <select value={cid} onChange={(e) => setCid(e.target.value)}>
                  {controllers.map((c) => <option key={c.id} value={c.id}>{c.name} — {c.base_url}</option>)}
                </select>
              </Field>
              {node}
              <button className="primary" disabled={busy} onClick={() => wrap(async () => {
                setBusy(true)
                try {
                  const d = await api(`inventories/${inv.id}/import-controller`, { method: 'POST', json: { controller_id: Number(cid) } })
                  let msg = `Imported ${d.imported} host(s): ${d.agents} agent + ${d.ssh} SSH`
                  if (d.skipped) msg += ` (${d.skipped} skipped)`
                  if (d.errors && d.errors.length) msg += `\n\nNote: ${d.errors.join('; ')}`
                  alert(msg); onDone()
                } finally { setBusy(false) }
              })}>{busy ? 'Importing…' : 'Import'}</button>
            </>
          )}
    </Modal>
  )
}


// `key=value` per line <-> {key: value}. One line per variable is the shape
// Ansible's own group_vars files have, and it sidesteps the question of what
// separates two variables on one line: an INI inventory cannot carry a value
// with whitespace in it anyway, so the server drops such a value rather than
// quote it, and the editor should not imply otherwise.
export function parseVars(text) {
  const out = {}
  for (const raw of String(text || '').split('\n')) {
    const line = raw.trim()
    if (!line || line.startsWith('#')) continue
    const eq = line.indexOf('=')
    if (eq <= 0) continue
    out[line.slice(0, eq).trim()] = line.slice(eq + 1).trim()
  }
  return out
}

export function formatVars(obj) {
  return Object.entries(obj || {}).map(([k, v]) => `${k}=${v}`).join('\n')
}

// Shared by a host's row and by a group, because they are the same editor over
// the same validation -- only the endpoint differs.
function VarsEditor({ title, hint, initial, onSave, onClose }) {
  const [text, setText] = useState(formatVars(initial))
  const { wrap, node } = useErr()
  return (
    <Modal title={title} onClose={onClose}>
      <div className="muted" style={{ margin: '4px 0' }}>{hint}</div>
      <Field label="One key=value per line">
        <textarea value={text} rows={6} autoFocus spellCheck={false}
          style={{ width: '100%', fontFamily: 'monospace' }}
          placeholder={'ansible_python_interpreter=/usr/local/bin/python3-sysible'}
          onChange={(e) => setText(e.target.value)} />
      </Field>
      {node}
      <button className="primary" onClick={() => wrap(async () => {
        await onSave(parseVars(text)); onClose()
      })}>Save</button>
    </Modal>
  )
}

export function VarsCell({ host, onSaved }) {
  const [open, setOpen] = useState(false)
  const vars = host.variables || {}
  const keys = Object.keys(vars)
  // The interpreter is the one almost everybody is here for, so show its value
  // rather than a count that says nothing about whether it is the right path.
  const interp = vars.ansible_python_interpreter
  return (
    <>
      <button className="ghost sm" style={{ font: 'inherit', padding: '1px 4px' }}
        title={keys.length ? formatVars(vars) : 'Ansible variables for this host alone'}
        onClick={() => setOpen(true)}>
        {interp
          ? <code>{String(interp).split('/').pop()}</code>
          : keys.length
            ? `${keys.length} var${keys.length > 1 ? 's' : ''}`
            : <span className="faint">set…</span>}
      </button>
      {open && <VarsEditor
        title={`Variables — ${host.name}`}
        hint="Written onto this host's line in the generated inventory. Host variables beat group variables, which is Ansible's own precedence."
        initial={vars}
        onSave={async (variables) => { await api('hosts/' + host.id, { method: 'PATCH', json: { variables } }); onSaved() }}
        onClose={() => setOpen(false)} />}
    </>
  )
}

// Variables for a whole group, written as [<group>:vars].
//
// This is the level the reported problem lives at. An interpreter path is true
// of every SUSE VM in an inventory, not of one of them, and the only field that
// could express it -- "Python for Ansible" in Build infrastructure -- reaches
// only VMs that SLEP builds. For a plain playbook run there was nowhere to say
// it once, so it would have meant editing eight host rows and remembering the
// ninth.
export function GroupVars({ inv, hosts, onClose }) {
  const [gv, setGv] = useState(null)
  const [editing, setEditing] = useState(null)
  const load = () => api(`inventories/${inv.id}/group-vars`).then((d) => setGv(d.group_vars || {}))
  useEffect(() => { load() }, [])
  // Every group that exists on a host, plus any that already carries variables
  // (a group whose last host was deleted still has its settings, and hiding
  // them would make them unremovable).
  const fromHosts = new Set()
  for (const h of hosts) for (const g of String(h.groups || '').split(',')) if (g.trim()) fromHosts.add(g.trim())
  const groups = [...new Set([...fromHosts, ...Object.keys(gv || {})])].sort()
  return (
    <Modal title={`Group variables — ${inv.name}`} onClose={onClose}>
      <div className="muted" style={{ margin: '4px 0' }}>
        Applied to every host in the group, as <code>[group:vars]</code>. A host's own
        variables win over these.
      </div>
      {gv === null
        ? <div className="muted">Loading…</div>
        : groups.length === 0
          ? <div className="muted">No groups yet — give a host some groups first.</div>
          : (
            <table>
              <thead><tr><th>Group</th><th>Variables</th><th></th></tr></thead>
              <tbody>
                {groups.map((g) => (
                  <tr key={g}>
                    <td><code>[{g}]</code></td>
                    <td className="muted" style={{ whiteSpace: 'pre', fontFamily: 'monospace', fontSize: '0.9em' }}>
                      {formatVars((gv || {})[g]) || <span className="faint">none</span>}
                    </td>
                    <td><button className="ghost sm" onClick={() => setEditing(g)}>Edit</button></td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
      {editing && <VarsEditor
        title={`Variables — [${editing}]`}
        hint={`Applied to every host in [${editing}]. Clearing the box removes them.`}
        initial={(gv || {})[editing] || {}}
        onSave={async (variables) => {
          await api(`inventories/${inv.id}/group-vars/${encodeURIComponent(editing)}`,
                    { method: 'PUT', json: { variables } })
          await load()
        }}
        onClose={() => setEditing(null)} />}
    </Modal>
  )
}

function GroupsCell({ host, onSaved }) {
  const [editing, setEditing] = React.useState(false)
  const [val, setVal] = React.useState(host.groups || '')
  const [busy, setBusy] = React.useState(false)
  const save = async () => {
    setBusy(true)
    try {
      await api('hosts/' + host.id, { method: 'PATCH', json: { groups: val } })
      setEditing(false)
      onSaved()
    } finally { setBusy(false) }
  }
  if (!editing) {
    return (
      <button className="ghost sm" style={{ font: 'inherit', padding: '1px 4px' }}
              title="Comma-separated Ansible groups, e.g. suse,web"
              onClick={() => { setVal(host.groups || ''); setEditing(true) }}>
        {host.groups
          ? host.groups.split(',').filter(Boolean).map((g) => '[' + g + ']').join(' ')
          : <span className="faint">add groups…</span>}
      </button>
    )
  }
  return (
    <span className="row" style={{ gap: 4 }}>
      <input value={val} autoFocus disabled={busy} style={{ width: 160 }}
             placeholder="suse,web"
             onChange={(e) => setVal(e.target.value)}
             onKeyDown={(e) => { if (e.key === 'Enter') save(); if (e.key === 'Escape') setEditing(false) }} />
      <button className="ghost sm" disabled={busy} onClick={save}>Save</button>
      <button className="ghost sm" disabled={busy} onClick={() => setEditing(false)}>Cancel</button>
    </span>
  )
}
