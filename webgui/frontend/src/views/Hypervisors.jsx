import React, { useEffect, useState } from 'react'
import { api, canWrite, getRole } from '../api.js'
import { Field, Modal, useErr, CopyButton } from '../ui.jsx'

// A hypervisor is a HOST, not a property of one project.
//
// It used to be reachable only from inside the Build-infrastructure wizard: pick
// the libvirt provider, then pick "Remote KVM host over SSH", and only then did
// the buttons that install libvirt, repair the storage permissions and explain a
// failed boot appear. Nothing in the rail said hypervisors existed at all --
// reported, in as many words, as "I don't see a hypervisor option on SLEP" -- and
// every project re-typed the same host, user and URI by hand.
//
// So they live here, beside Jump Hosts and Controllers, which are the same kind
// of thing: something out on the network that SLEP reaches into.
//
// NO PASSWORD IS SAVED. SLEP's managed key is the way in; a password is typed at
// the moment it is needed -- installing that key the first time, or sudo for a
// host action -- and is never written down. Saving one would create a store of
// SSH passwords to operator-chosen hosts, which is a much bigger thing than
// saving some typing.
export default function Hypervisors() {
  const [rows, setRows] = useState([])
  const [add, setAdd] = useState(false)
  const [edit, setEdit] = useState(null)
  const [manage, setManage] = useState(null)
  const load = () => api('hypervisors').then((d) => setRows(d.hypervisors || [])).catch(() => {})
  useEffect(() => { load() }, [])
  const writable = canWrite()
  return (
    <>
      <h2>Hypervisors</h2>
      <div className="muted" style={{ marginBottom: 10 }}>
        The KVM/libvirt hosts this platform builds VMs on. Save one here and every project
        can pick it instead of retyping the address — and the host-level jobs
        (install libvirt, repair storage permissions, explain a VM that never got an address)
        all run from <b>Manage</b>, without hunting through a project wizard.
      </div>
      {writable && (
        <div className="row" style={{ marginBottom: 12 }}>
          <button className="primary" onClick={() => setAdd(true)}>+ Add hypervisor</button>
        </div>
      )}
      {rows.length === 0 ? (
        /* TELL A READ-ONLY OPERATOR THAT, rather than instructing them to use a
           button that is not on their screen. Reported as "I don't see the
           'create' function for creating hypervisors": the + Add hypervisor
           button is behind canWrite(), and this text went on saying "Add one"
           regardless -- so a viewer was told to do something with no control to
           do it with, and nothing anywhere said why. Same shape as the fault the
           IdP's own comment warns about: a role check that fails quietly reads as
           a missing feature. */
        writable ? (
          <div className="muted">
            No hypervisors yet. Add one — for the SLEP host itself use
            <span className="mono"> qemu:///system</span>, or
            <span className="mono"> qemu+ssh://user@host/system</span> for a remote KVM box.
          </div>
        ) : (
          <div className="muted">
            No hypervisors yet, and this account cannot add one: adding a hypervisor needs
            the <b>operator</b> or <b>superuser</b> role and this session is
            <b> {getRole() || 'not carrying a role'}</b>. An administrator can change it in
            SLOP under <b>Administration → Accounts</b>.
          </div>
        )
      ) : (
        <table>
          <thead>
            <tr><th>Name</th><th>Connection</th><th>Network / Pool</th><th></th></tr>
          </thead>
          <tbody>
            {rows.map((h) => (
              <tr key={h.id}>
                <td>{h.name}</td>
                <td className="mono muted" style={{ maxWidth: 360, overflowWrap: 'anywhere' }}>{h.uri}</td>
                <td className="muted">{h.network} / {h.pool}</td>
                <td style={{ textAlign: 'right', whiteSpace: 'nowrap' }}>
                  <button className="ghost sm" onClick={() => setManage(h)}>Manage</button>
                  {writable && <button className="ghost sm" style={{ marginLeft: 6 }} onClick={() => setEdit(h)}>Edit</button>}
                  {writable && (
                    <button className="danger ghost sm" style={{ marginLeft: 6 }}
                      onClick={async () => {
                        if (!confirm(`Forget hypervisor “${h.name}”?\n\nNothing on the host is touched and no project changes — `
                          + `a project's connection URI lives in its own variables.tf, so an apply keeps working.`)) return
                        await api('hypervisors/' + h.id, { method: 'DELETE' }); load()
                      }}>Forget</button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {add && <HypervisorForm onClose={() => setAdd(false)}
        /* keepOpen: a save that goes on to PREPARE the host has a result worth
           reading -- which step installed what, and which one stopped. Closing
           the dialog the moment the record is written would throw that away and
           leave "did it work?" answerable only by opening Manage again. */
        onDone={(o) => { if (!(o && o.keepOpen)) setAdd(false); load() }} />}
      {edit && <HypervisorForm hv={edit} onClose={() => setEdit(null)} onDone={() => { setEdit(null); load() }} />}
      {manage && <ManageHypervisor hv={manage} onClose={() => setManage(null)} />}
    </>
  )
}

// Local vs remote decides the URI, exactly as the wizard's connection block does.
function HypervisorForm({ hv, onClose, onDone }) {
  const remote = /^qemu\+/.test(hv?.uri || '')
  const [name, setName] = useState(hv?.name || '')
  const [mode, setMode] = useState(hv ? (remote ? 'remote' : 'local') : 'remote')
  const [host, setHost] = useState(hv?.host || '')
  const [username, setUsername] = useState(hv?.username || 'root')
  const [port, setPort] = useState(String(hv?.port || 22))
  const [network, setNetwork] = useState(hv?.network || 'default')
  const [pool, setPool] = useState(hv?.pool || 'default')
  const { wrap, node } = useErr()

  // NO HOST, NO URI. Assembling qemu+ssh://user@/system with the host field empty
  // produces a URI libvirt cannot parse; it falls back to its default and the
  // operator gets "connect to host localhost port 22: Connection refused", which
  // names neither the real problem nor this field.
  const [nets, setNets] = useState([])
  const [pools, setPools] = useState([])
  const [disc, setDisc] = useState('')
  const [discNote, setDiscNote] = useState('')
  const [prep, setPrep] = useState(false)
  const [prepPw, setPrepPw] = useState('')
  const [prepRes, setPrepRes] = useState(null)
  const [saving, setSaving] = useState('')

  // ASKING THE HOST WHAT IT HAS, in one place: the button below and the prepare
  // step both need it. Preparing is what CREATES the default network and pool, so
  // after a successful prepare this runs on its own -- reported as "You have to
  // prepare the host before you can list the network and storage. Why would this
  // button make any sense". It did not: it sat ABOVE the prepare step and the
  // only thing an unprepared host can answer with is
  // "failed to connect to the hypervisor ... Permission denied".
  const listNetsPools = async (u) => {
    const target = u || uri
    if (!target) return
    setDisc('busy'); setDiscNote('')
    try {
      const d = await api('infra/hypervisor-networks', { method: 'POST', json: { uri: target } })
      setNets(d.networks || []); setPools(d.pools || [])
      if (!(d.networks || []).length && !(d.pools || []).length) {
        setDiscNote(d.output || 'Nothing to list yet — prepare the host first, then refresh.')
      }
    } catch (e) {
      setDiscNote('Could not ask that host: ' + String(e.message || e))
    } finally { setDisc('') }
  }

  const uri = mode === 'local'
    ? 'qemu:///system'
    : (host.trim() ? `qemu+ssh://${username.trim() || 'root'}@${host.trim()}${port && port !== '22' ? ':' + port : ''}/system?no_verify=1` : '')

  return (
    <Modal title={hv ? `Edit ${hv.name}` : 'Add hypervisor'} onClose={onClose}>
      <Field label="Name"><input value={name} onChange={(e) => setName(e.target.value)} autoFocus placeholder="kvm-1" /></Field>
      <Field label="Where it runs">
        <select value={mode} onChange={(e) => setMode(e.target.value)}>
          <option value="local">This host (qemu:///system)</option>
          <option value="remote">Remote KVM host over SSH</option>
        </select>
      </Field>
      {mode === 'remote' && (
        <>
          <Field label="Host (address)"><input value={host} onChange={(e) => setHost(e.target.value)} placeholder="kvm-1.lan" /></Field>
          <div className="row" style={{ gap: 10 }}>
            <Field label="SSH username"><input value={username} onChange={(e) => setUsername(e.target.value)} placeholder="root" /></Field>
            {/* DIGITS ONLY. Typing a word here assembled
                qemu+ssh://user@host:sysible/system -- a URI libvirt cannot parse --
                while the SAVED record got Number(port) || 22, so the stored port and
                the stored URI disagreed about the same host. Seen in a real Add
                dialog with "sysible" in this field. */}
            <Field label="Port"><input value={port} inputMode="numeric" placeholder="22"
                   onChange={(e) => setPort(e.target.value.replace(/[^0-9]/g, ''))} /></Field>
          </div>
        </>
      )}
      <Field label="Connection URI (assembled)">
        <input value={uri} readOnly style={{ fontFamily: 'ui-monospace,monospace', fontSize: 12, opacity: 0.85 }} />
      </Field>
      <div className="faint" style={{ fontSize: 11.5, marginTop: -4 }}>
        No password is stored. SLEP uses its managed key; you are asked for a password only
        when one is genuinely needed, and it is used once.
      </div>
      {/* PREPARING THE HOST BELONGS HERE, not only behind Manage.
          Reported as "the menu was supposed to also be able to 'prepare' the
          hypervisors with all needed software and create the network/domain etc".
          Everything needed already existed -- /infra/hypervisor-provision installs
          qemu-kvm, libvirt and virtinst for the host's own package family, starts
          the daemon, adds the SSH account to the libvirt group, and defines,
          builds and autostarts the default pool and network. What did not exist
          was any way to reach it while ADDING a host: the button lived in the
          Manage dialog, which only opens once the host is already in the list. So
          adding a brand-new KVM host recorded a connection to something that was
          not a hypervisor yet, and said nothing about it. */}
      {!hv && mode === 'remote' && (
        <div style={{ marginTop: 10, padding: 10, border: '1px solid var(--line)', borderRadius: 8 }}>
          <label className="row" style={{ gap: 8, alignItems: 'flex-start', cursor: 'pointer' }}>
            <input type="checkbox" checked={prep} style={{ flex: '0 0 auto', marginTop: 2 }}
                   onChange={(e) => setPrep(e.target.checked)} />
            <span style={{ fontSize: 13 }}>
              <b>Prepare this host now</b>
              <div className="muted" style={{ fontSize: 12, marginTop: 2 }}>
                Install qemu-kvm, libvirt and virtinst for its distribution, start the daemon,
                and define the default pool and network. Safe to re-run, and it refuses outright
                on a CPU with no hardware virtualisation rather than building something too slow
                to use.
              </div>
            </span>
          </label>
          {prep && (
            <div style={{ marginTop: 8 }}>
              <Field label="Host password (used once — for sudo; or vault.NAME)">
                <input type="password" value={prepPw} autoComplete="off"
                       onChange={(e) => setPrepPw(e.target.value)} />
              </Field>
              <div className="faint" style={{ fontSize: 11.5, marginTop: -4 }}>
                Installing packages needs root on that host. The password is used for this one
                call and is never saved.
              </div>
            </div>
          )}
        </div>
      )}
      {!hv && mode === 'local' && (
        <div className="faint" style={{ fontSize: 11.5, marginTop: 8 }}>
          Preparing runs over SSH, so it is offered for a remote host. For this host, use
          <b> Manage → Make this a hypervisor</b> after saving.
        </div>
      )}
      {prepRes && (
        <div style={{ marginTop: 10 }}>
          <div style={{ fontSize: 12.5, color: prepRes.ok ? 'var(--green-bright)' : 'var(--danger)' }}>
            {prepRes.output}
          </div>
          {(prepRes.steps || []).map((st, i) => (
            <div key={i} className="row" style={{ gap: 8, fontSize: 12, alignItems: 'flex-start', marginTop: 3 }}>
              <span style={{ width: 12, flex: '0 0 auto', color: st.status === 'failed' ? 'var(--danger)' : 'var(--green-bright)' }}>
                {st.status === 'failed' ? '\u2717' : '\u2713'}
              </span>
              <span style={{ width: 200, flex: '0 0 auto' }}>{st.label}</span>
              <span className="muted" style={{ whiteSpace: 'pre-wrap', flex: 1, minWidth: 0 }}>{st.detail}</span>
            </div>
          ))}
        </div>
      )}
      {/* OFFER WHAT IS ACTUALLY THERE, rather than asking for a name typed blind.
          Reported as "I can't select network or storage without the creation
          function". /infra/hypervisor-networks already returns {networks, pools}
          with {name, active} for each, and its own docstring says it exists "so
          the wizard can offer what ACTUALLY exists as dropdowns" -- but only the
          project wizard ever called it. This form asked for free text, so the two
          commonest apply blockers (naming a network the host calls something else,
          or one that is defined but inactive) were as easy to create here as ever.
          Free text stays as the fallback: virsh may not be installed on the SLEP
          host, and a host that has not been prepared yet has nothing to list. */}
      <div className="faint" style={{ fontSize: 11.5, marginTop: 6 }}>
        Preparing the host creates these, so they are filled in once it succeeds. For a host
        that is already a hypervisor, refresh to list what it has.
      </div>
      <div className="row" style={{ gap: 10 }}>
        <Field label="Network">
          {nets.length ? (
            <select value={network} onChange={(e) => setNetwork(e.target.value)}>
              {nets.map((n) => (
                <option key={n.name} value={n.name}>{n.name}{n.active ? '' : ' (inactive)'}</option>
              ))}
            </select>
          ) : (
            <input value={network} onChange={(e) => setNetwork(e.target.value)} placeholder="default" />
          )}
        </Field>
        <Field label="Storage pool">
          {pools.length ? (
            <select value={pool} onChange={(e) => setPool(e.target.value)}>
              {pools.map((n) => (
                <option key={n.name} value={n.name}>{n.name}{n.active ? '' : ' (inactive)'}</option>
              ))}
            </select>
          ) : (
            <input value={pool} onChange={(e) => setPool(e.target.value)} placeholder="default" />
          )}
        </Field>
      </div>
      <div className="row" style={{ gap: 8, alignItems: 'center', marginTop: -2 }}>
        <button className="ghost sm" disabled={!uri || disc === 'busy'}
                onClick={() => wrap(() => listNetsPools())}>
          {disc === 'busy' ? 'Asking the host\u2026' : '\u{1F504} Refresh from the host'}
        </button>
        {(nets.length > 0 || pools.length > 0) && (
          <span className="faint" style={{ fontSize: 11.5 }}>
            {nets.length} network(s), {pools.length} pool(s) found.
          </span>
        )}
      </div>
      {discNote && <div className="faint" style={{ fontSize: 11.5, marginTop: 2 }}>{discNote}</div>}
      {node}
      <div className="row" style={{ marginTop: 12, justifyContent: 'flex-end' }}>
        <button className="ghost sm" disabled={!!saving} onClick={onClose}>
          {prepRes ? 'Close' : 'Cancel'}
        </button>
        <button className="primary sm" disabled={!!saving || !name.trim() || !uri || (prep && !prepPw.trim())}
                onClick={() => wrap(async () => {
          const body = {
            name: name.trim(), uri, network: network.trim() || 'default', pool: pool.trim() || 'default',
            host: mode === 'remote' ? host.trim() : '',
            username: username.trim() || 'root', port: Number(port) || 22,
          }
          setPrepRes(null)
          setSaving('saving')
          let created = null
          try {
            if (hv) await api('hypervisors/' + hv.id, { method: 'PATCH', json: body })
            else created = await api('hypervisors', { method: 'POST', json: body })
          } finally { setSaving('') }
          // THE HOST IS SAVED EITHER WAY. Preparing is a second, long call over
          // SSH, and a host that was added but not prepared is a real state worth
          // keeping -- so a failure here must not throw the record away or look
          // like the add failed. The list is refreshed first, then the result of
          // the prepare is shown in place.
          if (!hv && prep && created && created.id) {
            onDone({ keepOpen: true })
            setSaving('preparing')
            try {
              const pr = await api('infra/hypervisor-provision', {
                method: 'POST',
                json: { hypervisor_id: created.id, password: prepPw.trim() },
              })
              setPrepRes(pr)
              // The pool and network now EXIST because preparing just made them,
              // so fill the fields instead of leaving the operator to go and ask.
              if (pr && pr.ok) await listNetsPools()
            } catch (e) {
              setPrepRes({ ok: false, steps: [],
                           output: 'Added, but preparing it failed: ' + String(e.message || e) })
            } finally { setSaving('') }
            return
          }
          onDone()
        })}>{saving === 'preparing' ? 'Preparing\u2026' : saving ? 'Saving\u2026' : (prep ? 'Save + prepare' : 'Save')}</button>
      </div>
    </Modal>
  )
}

// Everything that is done TO a host, in one place, with the host already chosen.
const ACTIONS = [
  ['infra/hypervisor-provision', '\u{1F6E0} Make this a hypervisor', false,
    'Install qemu-kvm, libvirt and virtinst for this host’s distribution, start the daemon, and define the default pool and network. Safe to re-run.'],
  ['infra/hypervisor-permissions', '\u{1F50E} Check storage permissions', false,
    'Report why a VM cannot open its own disk — probing as the VM process is really credentialed, not as root. Changes nothing.'],
  ['infra/hypervisor-why-no-ip', '\u{1F4A1} Why did a VM get no IP?', false,
    'Read each VM’s state, its DHCP lease, qemu’s own log and any security denial, and say which one explains it. Changes nothing.'],
  ['infra/hypervisor-fix-permissions', '\u{1F527} Fix permissions', true,
    'Make the pool traversable and every volume readable by the VM process, clear the owner libvirt saved, and allow qemu to read the pool.'],
]

function ManageHypervisor({ hv, onClose }) {
  const [pw, setPw] = useState('')
  const [busy, setBusy] = useState('')
  const [res, setRes] = useState(null)
  const { wrap, node } = useErr()
  const writable = canWrite()

  // Read-only, and it takes the hypervisor's URI rather than an SSH target, so
  // it does not go through run() below.
  //
  // /infra/list-vms existed and nothing called it. Its docstring said it was for
  // "the Create form" and the Create form did not use it; no view, no test and no
  // doc mentioned it anywhere in the tree. An endpoint nothing calls is not a
  // feature, it is surface — in this case an authenticated POST that hands a URI
  // to virsh. It was worth having, though: "what is already running on this host"
  // is the first question anyone asks of a hypervisor, and this view is where
  // that question is now asked. So it is wired up rather than deleted.
  const listVms = () => wrap(async () => {
    setBusy('vms'); setRes(null)
    try {
      setRes(await api('infra/list-vms', { method: 'POST', json: { uri: hv.uri } }))
    } catch (e) {
      setRes({ ok: false, steps: [], output: String(e.message || e) })
    } finally { setBusy('') }
  })

  const run = (path) => wrap(async () => {
    setBusy(path); setRes(null)
    try {
      setRes(await api(path, {
        method: 'POST',
        json: {
          hypervisor_id: hv.id, password: pw.trim(),
          pool_dir: '/var/lib/libvirt/images',
          prefix: '', network: hv.network || 'default',
          set_remember_owner: true, fix_apparmor: true,
        },
      }))
    } catch (e) { setRes({ ok: false, steps: [], output: String(e.message || e) }) } finally { setBusy('') }
  })

  return (
    <Modal title={`Manage ${hv.name}`} onClose={onClose}>
      <div className="muted" style={{ marginTop: 0, fontSize: 12.5 }}>
        These run over SSH on <span className="mono">{(hv.username || 'root')}@{hv.host || 'this host'}</span>.
        The read-only checks need sudo there; the password is used for that one call and never saved.
      </div>
      <Field label="Host password (used once — for sudo; or vault.NAME)">
        <input type="password" value={pw} onChange={(e) => setPw(e.target.value)} autoComplete="off" />
      </Field>
      <div className="row" style={{ gap: 8, flexWrap: 'wrap', marginTop: 8 }}>
        <button className="ghost sm" disabled={!!busy} onClick={listVms}
          title="List the domains defined on this hypervisor (virsh list --all, read-only).
Needs no password: it goes over the connection URI, not SSH sudo.">
          {busy === 'vms' ? 'Working…' : '\u{1F5A5} VMs on this host'}
        </button>
        {ACTIONS.filter((a) => writable || !a[2]).map(([path, label, , title]) => (
          <button key={path} className="ghost sm" title={title} disabled={!!busy}
            onClick={() => run(path)}>{busy === path ? 'Working…' : label}</button>
        ))}
      </div>
      {busy && (
        <div className="muted" style={{ fontSize: 12.5, marginTop: 8 }}>
          Working on {hv.host || 'this host'}… installing packages over a slow link can take a few minutes.
        </div>
      )}
      {node}
      {res && (
        <div style={{ marginTop: 10 }}>
          <div className="row" style={{ alignItems: 'flex-start', gap: 8 }}>
            <div style={{ flex: 1, minWidth: 0, fontSize: 12.5, color: res.ok ? 'var(--green-bright)' : 'var(--danger)' }}>
              {res.ok ? '✓ ' : '✗ '}{res.output
                || (res.vms ? `${res.vms.length} domain(s) on ${hv.name}` : '')}
            </div>
            <CopyButton label="Copy result" title="Copy every step and its detail"
              text={() => [res.output, ''].concat((res.steps || []).map(
                (st) => `${st.status === 'failed' ? '✗' : '✓'} ${st.label}: ${st.detail}`)).join('\n')} />
          </div>
          {res.vms && (
            res.vms.length ? (
              <div style={{ marginTop: 6 }}>
                {res.vms.map((v) => (
                  <div key={v.name} className="row" style={{ gap: 8, fontSize: 12, marginTop: 2 }}>
                    <span className="mono" style={{ width: 220, flex: '0 0 auto' }}>{v.name}</span>
                    <span className="muted">{v.state}</span>
                  </div>
                ))}
              </div>
            ) : (
              <div className="muted" style={{ fontSize: 12.5, marginTop: 6 }}>
                No domains are defined on this hypervisor yet.
              </div>
            )
          )}
          {(res.steps || []).map((st, i) => (
            <div key={i} className="row" style={{ gap: 8, fontSize: 12, alignItems: 'flex-start', marginTop: 3 }}>
              <span style={{ width: 12, flex: '0 0 auto', color: st.status === 'failed' ? 'var(--danger)' : 'var(--green-bright)' }}>
                {st.status === 'failed' ? '✗' : '✓'}
              </span>
              <span style={{ width: 200, flex: '0 0 auto' }}>{st.label}</span>
              <span className="muted" style={{ whiteSpace: 'pre-wrap', flex: 1, minWidth: 0 }}>{st.detail}</span>
            </div>
          ))}
        </div>
      )}
      <div className="row" style={{ marginTop: 12, justifyContent: 'flex-end' }}>
        <button className="ghost sm" onClick={onClose}>Close</button>
      </div>
    </Modal>
  )
}
