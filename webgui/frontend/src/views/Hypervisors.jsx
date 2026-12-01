import React, { useEffect, useState } from 'react'
import { api, apiUrl, canWrite, getRole, getToken } from '../api.js'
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
// IS THIS ADDRESS USABLE? Mirrors _host_problem in the backend, which is the one
// that decides -- this exists so the operator is told at the field instead of
// after pressing Save.
//
// "172..16.100.138" was accepted by every charset check in the platform: it
// starts alphanumeric, ends alphanumeric, and dots are legal in between. So it
// saved, and every action against the record then failed with "Could not resolve
// hostname", which reads as DNS being broken. Reported twice -- as the error not
// clearing when the IP was corrected, and then as "there's no way to put in a
// password", the operator reaching for a credential because nothing said the
// address was the problem.
const hostProblem = (h) => {
  const s = (h || '').trim()
  if (!s) return ''                                   // empty is "not yet", not "wrong"
  if (/^\[[0-9A-Fa-f:]+\]$/.test(s)) return ''        // [IPv6], which uses :: not ..
  if (s.includes('..') || s.startsWith('.') || s.endsWith('.')) {
    return 'That address has an empty part (a doubled or stray dot).'
  }
  if (/^[0-9.]+$/.test(s)) {
    const parts = s.split('.')
    if (parts.length !== 4 || parts.some((p) => p === '' || Number(p) > 255)) {
      return 'An IPv4 address is four numbers from 0 to 255, separated by single dots.'
    }
  }
  return ''
}

// The address the operator almost certainly meant -- offered, never imposed.
const suggestHost = (h) => {
  const s = (h || '').trim().replace(/\.{2,}/g, '.').replace(/^\.+|\.+$/g, '')
  return hostProblem(s) ? '' : s
}

// HOW THIS HOST IS REACHED, in words rather than in a URI.
//
// The Connection column printed the assembled URI raw --
// "qemu+ssh://sysible@172.16.100.135/system?no_verify=1" -- wrapped across two
// lines in a table. Everything an operator wants from that column (which machine,
// as whom, local or remote) is in there, buried between a scheme, a path and a
// query parameter that never change. Reported as: it "should not just have the
// uri it's not professional".
//
// The URI is still the truth and is still available -- on the row's title and in
// the Edit dialog, which is where it can be changed -- but the column now reads
// as a description of a connection.
const describeConnection = (hv) => {
  const uri = String(hv.uri || '')
  if (!uri) return { who: '—', how: 'no connection set' }
  if (/^qemu:\/\/\//.test(uri)) {
    return { who: 'This machine', how: 'local socket \u00b7 qemu:///system' }
  }
  const m = /^qemu\+ssh:\/\/(?:([^@/]+)@)?([^/:]+)(?::(\d+))?\//.exec(uri)
  if (m) {
    const port = m[3] || String(hv.port || 22)
    return {
      who: (m[1] || hv.username || 'root') + '@' + m[2],
      how: 'over SSH' + (port !== '22' ? ' \u00b7 port ' + port : ''),
    }
  }
  // Anything else is a URI this UI does not pretend to understand; show it
  // rather than mislabel it.
  return { who: uri, how: '' }
}

// Is this the host refusing our credentials, rather than any other failure?
// Only this case has a remedy on the screen, so only this case may offer one --
// an offer to install a key in answer to "network is unreachable" would be noise.
const _isAuthRefusal = (s) => /permission denied|publickey|authentication fail/i.test(String(s || ''))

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
                <td style={{ maxWidth: 360 }} title={h.uri}>
                  {(() => {
                    const c = describeConnection(h)
                    return (
                      <>
                        <div className="mono" style={{ overflowWrap: 'anywhere' }}>{c.who}</div>
                        {c.how && (
                          <div className="muted" style={{ fontSize: 11.5, marginTop: 1 }}>{c.how}</div>
                        )}
                      </>
                    )
                  })()}
                </td>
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
  // What to tell the operator after a save. A brand-new remote host is recorded
  // but is NOT a hypervisor yet, and saying nothing about that is how a
  // connection to something that cannot run a VM ends up in the list looking
  // finished -- which is what the old in-dialog prepare was added to avoid, and
  // what must not come back now that it has moved to Manage.
  const [savedNote, setSavedNote] = useState('')
  // ASK FOR THE PASSWORD EXACTLY WHEN ONE IS NEEDED, which is what the note under
  // the URI promises. "Refresh from the host" reaches libvirt over qemu+ssh, and
  // that authenticates with SLEP's managed KEY alone -- there is no password path
  // in it at all. So on a host that has not been given the key yet it fails with
  //   Permission denied (publickey,password)
  // and this screen, which has no password anywhere, offered nothing to do about
  // it. Observed as "on this screen there's no password".
  const [keyFix, setKeyFix] = useState('')     // the refusal text, when that is why
  const [keyPw, setKeyPw] = useState('')
  const [keyRes, setKeyRes] = useState(null)
  const [saving, setSaving] = useState('')
  // THE RECORD WE JUST CREATED, so a second click does not add a second host.
  //
  // This dialog stays open after a prepare so its step list can be read, and the
  // handler decided between POST and PATCH on `hv` alone -- which is null for an
  // Add. So every further click on the button POSTed again: "it's registering the
  // hypervisor every time I click Save + prepare". One duplicate per click.
  const [savedId, setSavedId] = useState(hv?.id || null)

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
      // The host answered, so whatever was refused before is not refused now.
      if ((d.networks || []).length || (d.pools || []).length) setKeyFix('')
      else if (_isAuthRefusal(d.output)) setKeyFix(d.output)
    } catch (e) {
      const msg = String(e.message || e)
      setDiscNote('Could not ask that host: ' + msg)
      if (_isAuthRefusal(msg)) setKeyFix(msg)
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
          {hostProblem(host) && (
            <div style={{ color: 'var(--danger)', fontSize: 12, marginTop: -4 }}>
              {hostProblem(host)}
              {suggestHost(host) && (
                <> Did you mean <button className="ghost sm" style={{ padding: '0 6px' }}
                                        onClick={() => setHost(suggestHost(host))}>
                     <span className="mono">{suggestHost(host)}</span>
                   </button>?</>
              )}
            </div>
          )}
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
      {/* PREPARING AND TESTING ARE NOT PART OF SAVING A RECORD.
          This dialog had a "Prepare this host now" CHECKBOX and the action row had
          a "Prepare host" BUTTON -- two affordances for one job, and the checkbox
          only rendered while ADDING, so on an edit the button was visible and
          permanently disabled with no password field to enable it. Reported as
          "the Prepare host and save changes UI doesn't really make sense and it's
          clunky".
          It was also wrong in a way that cost real time: preparing sent only the
          hypervisor id, so the server read the address off the SAVED record.
          Correcting a mistyped address in this form and clicking Prepare prepared
          the OLD address and reported the same failure again -- "This error isn't
          resolving when I correct the IP".
          So this dialog now does one thing: describe a host and save it. Preparing
          and testing live in Manage, which is where every other host-level job
          already is, and which always acts on the record as saved. */}
      {savedNote && (
        <div style={{ fontSize: 11.5, marginTop: 8, color: 'var(--green-bright)' }}>
          {savedNote}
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
        A host that is not a hypervisor yet has no network or pool to list — preparing it
        from <b>Manage</b> creates them. For one that is already a hypervisor, refresh to
        list what it has.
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
      {/* THE ONE PASSWORD THIS SCREEN EVER NEEDS, and only once the host has said
          it needs it. Reaching libvirt uses SLEP's managed key alone, so a host
          that has not been given the key refuses with "Permission denied
          (publickey,password)" and nothing here could put that right. */}
      {keyFix && mode === 'remote' && !!host.trim() && (
        <div style={{ marginTop: 8, padding: 10, border: '1px solid var(--line)', borderRadius: 8 }}>
          <div style={{ fontSize: 12.5, color: 'var(--danger)' }}>
            ✗ {host.trim()} refused SLEP's key.
          </div>
          <div className="muted" style={{ fontSize: 11.5, marginTop: 2 }}>
            Give the host password once and SLEP installs its key; after that this host
            needs no password again. The password is used for this one call and is never saved.
          </div>
          <div className="row" style={{ gap: 10, marginTop: 8, alignItems: 'flex-end' }}>
            <Field label="Host password (used once; or vault.NAME)">
              <input type="password" value={keyPw} autoComplete="off"
                     onChange={(e) => setKeyPw(e.target.value)} />
            </Field>
            <button className="primary sm" style={{ whiteSpace: 'nowrap' }}
                    disabled={saving === 'key' || !keyPw.trim()}
                    onClick={() => wrap(async () => {
              setSaving('key'); setKeyRes(null)
              try {
                const r = await api('infra/install-hypervisor-key', {
                  method: 'POST',
                  json: { host: host.trim(), user: username.trim() || 'root', password: keyPw.trim() },
                })
                setKeyRes(r)
                if (r && r.ok !== false) {
                  setKeyPw(''); setKeyFix('')
                  // It worked, so the thing that just failed should now succeed --
                  // doing it here saves the operator pressing Refresh to find out.
                  await listNetsPools()
                }
              } catch (e) {
                setKeyRes({ ok: false, output: String(e.message || e) })
              } finally { setSaving('') }
            })}>{saving === 'key' ? 'Installing…' : '\u{1F510} Install SLEP\u2019s key'}</button>
          </div>
          {keyRes && (
            <div style={{ fontSize: 12.5, marginTop: 4,
                          color: keyRes.ok === false ? 'var(--danger)' : 'var(--green-bright)' }}>
              {keyRes.ok === false ? '✗ ' : '✓ '}
              <span className="muted" style={{ whiteSpace: 'pre-wrap' }}>{keyRes.output}</span>
            </div>
          )}
        </div>
      )}
      {node}
      <div className="row" style={{ marginTop: 12, justifyContent: 'flex-end' }}>
        <button className="ghost sm" disabled={!!saving} onClick={onClose}>
          {savedNote ? 'Close' : 'Cancel'}
        </button>
        {/* ONE JOB, ONE BUTTON. See the note above: this dialog describes a host
            and saves it. Testing it and preparing it are host-level jobs and they
            live in Manage, next to the other four, so there is one place per job
            instead of two places that disagree about which address they act on. */}
        <button className="primary sm"
                disabled={!!saving || !name.trim() || !uri || !!hostProblem(host)}
                title={!name.trim() ? 'A name is required'
                                    : (!uri ? 'Set a host, or choose this machine'
                                            : (hostProblem(host) || ''))}
                onClick={() => wrap(async () => {
          const body = {
            name: name.trim(), uri, network: network.trim() || 'default', pool: pool.trim() || 'default',
            host: mode === 'remote' ? host.trim() : '',
            username: username.trim() || 'root', port: Number(port) || 22,
          }
          const isNew = !savedId
          setSavedNote('')
          setSaving('saving')
          try {
            // PATCH once anything exists -- the record this dialog created counts,
            // not just one it was opened on. Without this every further click on
            // the button POSTed again: "it's registering the hypervisor every time
            // I click Save + prepare", one duplicate per click.
            if (savedId) await api('hypervisors/' + savedId, { method: 'PATCH', json: body })
            else {
              const created = await api('hypervisors', { method: 'POST', json: body })
              if (created && created.id) setSavedId(created.id)
            }
            // SAY WHAT IS STILL MISSING. A saved record is not a hypervisor, and a
            // brand-new remote host almost certainly is not one yet -- the whole
            // reason preparing was once bolted into this dialog. Moving it out must
            // not go back to recording a connection to something that cannot run a
            // VM and saying nothing about it.
            setSavedNote(isNew && mode === 'remote'
              ? 'Saved. If this host is not a hypervisor yet, open Manage → Test this host to '
                + 'check it, then Make this a hypervisor to install libvirt.'
              : 'Saved.')
          } finally { setSaving('') }
          onDone({ keepOpen: true })
        })}>{saving === 'saving' ? 'Saving\u2026' : (savedId ? 'Save changes' : 'Save')}</button>
      </div>
    </Modal>
  )
}

// Everything that is done TO a host, in one place, with the host already chosen.
// Everything that is done TO a host, in one place, with the host already chosen.
//
// A FLAT LIST, not a wrapped row of chips. Six buttons of different widths reflowed
// into ragged rows with their explanations hidden in title= attributes, which is
// unreadable and unscannable -- "this menu should be a list and not so clunky".
// Each row now carries its own one-line description, and the ones that CHANGE the
// host say so in that line rather than looking identical to the read-only checks.
//
// `kind` because the three are not the same call: 'vms' goes over the connection
// URI with no password, 'stream' reads NDJSON back as the host works, and 'post'
// is a single request that answers when it is done.
const ACTIONS = [
  { path: 'infra/hypervisor-check', kind: 'post', writes: false,
    label: '\u{1F50C} Test this host',
    desc: 'Is it reachable, and is it a working hypervisor? Reports ssh, sudo, CPU '
        + 'virtualisation, libvirt and the default pool and network. Changes nothing.' },
  { path: 'infra/list-vms', kind: 'vms', writes: false,
    label: '\u{1F5A5} VMs on this host',
    desc: 'List the domains defined here. Needs no password — it goes over the '
        + 'connection URI, not SSH. Changes nothing.' },
  { path: 'infra/hypervisor-provision-stream', kind: 'stream', writes: true,
    label: '\u{1F6E0} Make this a hypervisor',
    desc: 'Install qemu-kvm, libvirt and virtinst for this host’s distribution, start '
        + 'the daemon, and define the default pool and network. Safe to re-run. '
        + 'CHANGES THIS HOST, and can take several minutes.' },
  { path: 'infra/hypervisor-permissions', kind: 'post', writes: false,
    label: '\u{1F50E} Check storage permissions',
    desc: 'Report why a VM cannot open its own disk, probing as the VM process is '
        + 'really credentialed rather than as root. Changes nothing.' },
  { path: 'infra/hypervisor-why-no-ip', kind: 'post', writes: false,
    label: '\u{1F4A1} Why did a VM get no IP?',
    desc: 'Read each VM’s state, its DHCP lease, qemu’s own log and any security '
        + 'denial, and say which one explains it. Changes nothing.' },
  { path: 'infra/hypervisor-fix-permissions', kind: 'post', writes: true,
    label: '\u{1F527} Fix permissions',
    desc: 'Make the pool traversable and every volume readable by the VM process, clear '
        + 'the owner libvirt saved, and allow qemu to read the pool. CHANGES THIS HOST.' },
]

function ManageHypervisor({ hv, onClose }) {
  const [pw, setPw] = useState('')
  const [busy, setBusy] = useState('')
  const [res, setRes] = useState(null)
  // Live output, for the one action that takes minutes. Kept separate from `res`
  // so a finished run still shows its log beside its verdict.
  const [log, setLog] = useState('')
  const [liveSteps, setLiveSteps] = useState([])
  const { wrap, node } = useErr()
  const writable = canWrite()
  const logRef = React.useRef(null)

  // Follow the newest line, the way a terminal does. Without this the pane fills
  // from the top and the step being worked on is the one off the bottom edge.
  useEffect(() => {
    const el = logRef.current
    if (el) el.scrollTop = el.scrollHeight
  }, [log, liveSteps])

  const reset = () => { setRes(null); setLog(''); setLiveSteps([]) }

  // Read-only, and it takes the hypervisor's URI rather than an SSH target, so
  // it does not go through run() below.
  const listVms = () => wrap(async () => {
    setBusy('infra/list-vms'); reset()
    try {
      setRes(await api('infra/list-vms', { method: 'POST', json: { uri: hv.uri } }))
    } catch (e) {
      setRes({ ok: false, steps: [], output: String(e.message || e) })
    } finally { setBusy('') }
  })

  const run = (path) => wrap(async () => {
    setBusy(path); reset()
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

  // WATCH IT HAPPEN. Preparing a host installs packages over SSH and can run for
  // minutes; the blocking call showed nothing at all until it finished, which is
  // indistinguishable from a hang. Reported as "preparing the host should show
  // some kind of progress bar, terminal or logs or something".
  //
  // The server streams NDJSON: one object per step as the host completes it, one
  // per line of other output, and a final verdict. Parsed here rather than
  // waiting for the body, which is the entire point.
  const runStream = (path) => wrap(async () => {
    setBusy(path); reset()
    const steps = []
    let acc = ''
    let ended = null
    try {
      const r = await fetch(apiUrl('/api/' + path), {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          ...(getToken() ? { Authorization: 'Bearer ' + getToken() } : {}),
        },
        body: JSON.stringify({ hypervisor_id: hv.id, password: pw.trim() }),
      })
      if (!r.ok || !r.body) {
        let detail = 'HTTP ' + r.status
        try { detail = (await r.json()).detail || detail } catch { /* not json */ }
        throw new Error(detail)
      }
      const reader = r.body.getReader()
      const dec = new TextDecoder()
      let buf = ''
      for (;;) {
        const { value, done } = await reader.read()
        if (done) break
        buf += dec.decode(value, { stream: true })
        let nl
        // A chunk can split a line anywhere, so only whole lines are parsed and
        // the remainder stays in the buffer for the next read.
        while ((nl = buf.indexOf('\n')) >= 0) {
          const line = buf.slice(0, nl).trim()
          buf = buf.slice(nl + 1)
          if (!line) continue
          let ev
          try { ev = JSON.parse(line) } catch { acc += line + '\n'; setLog(acc); continue }
          if (ev.type === 'step') {
            steps.push(ev); setLiveSteps(steps.slice())
            acc += (ev.status === 'failed' ? '✗ ' : '✓ ') + ev.label
                 + (ev.detail ? ': ' + ev.detail : '') + '\n'
            setLog(acc)
          } else if (ev.type === 'log') {
            acc += ev.text + '\n'; setLog(acc)
          } else if (ev.type === 'end') {
            setRes({ ok: ev.ok, steps, output: ev.output })
            ended = ev
          }
        }
      }
      // AND READ BACK WHAT IT JUST MADE. Preparing defines the default pool and
      // network, and sending the operator off to press another button to find
      // out whether they are really there is the same question again. The check
      // is read-only and quick, so a successful prepare confirms itself in the
      // same pane -- and its verdict replaces the prepare's, because "every step
      // ran" and "the host is now a working hypervisor" are not the same claim.
      if (ended && ended.ok) {
        acc += '\n— verifying —\n'; setLog(acc)
        try {
          const chk = await api('infra/hypervisor-check', {
            method: 'POST', json: { hypervisor_id: hv.id, password: pw.trim() },
          })
          for (const st of (chk.steps || [])) {
            acc += (st.status === 'failed' ? '\u2717 ' : '\u2713 ') + st.label
                 + (st.detail ? ': ' + st.detail : '') + '\n'
          }
          setLog(acc)
          setLiveSteps(chk.steps || steps)
          setRes({ ok: chk.ok, steps: chk.steps || [], output: chk.output })
        } catch (e) {
          // The prepare itself still succeeded; say so rather than recolouring it.
          acc += 'Could not verify afterwards: ' + String(e.message || e) + '\n'
          setLog(acc)
        }
      }
    } catch (e) {
      setRes({ ok: false, steps, output: 'Preparing the host failed: ' + String(e.message || e) })
    } finally { setBusy('') }
  })

  const fire = (a) => (a.kind === 'vms' ? listVms() : a.kind === 'stream' ? runStream(a.path) : run(a.path))
  // Everything but the VM list goes over SSH and needs sudo there.
  const needsPw = (a) => a.kind !== 'vms'
  // ONLY WHERE THEY CAN WORK. These run over SSH, so a record for THIS machine
  // (qemu:///system, no host) has nothing for them to reach: the server refuses
  // them with "A host is required" and every outcome is that error. The Add form
  // used to gate its prepare on mode === 'remote' for exactly this reason, and
  // moving the action here must not drop the guard. The VM list is fine either
  // way -- it goes over the connection URI, not SSH.
  const overSsh = (a) => a.kind !== 'vms'
  const local = !hv.host

  return (
    <Modal title={`Manage ${hv.name}`} onClose={onClose}>
      <div className="muted" style={{ marginTop: 0, fontSize: 12.5 }}>
        These run over SSH on <span className="mono">{(hv.username || 'root')}@{hv.host || 'this host'}</span>.
        They need sudo there; the password is used for that one call and never saved.
      </div>
      {local ? (
        <div className="faint" style={{ fontSize: 11.5, marginTop: 6 }}>
          This record is <span className="mono">qemu:///system</span> on the machine SLEP runs
          on, so the SSH jobs below do not apply to it. Listing its VMs still works.
        </div>
      ) : (
        <Field label="Host password (used once — for sudo; or vault.NAME)">
          <input type="password" value={pw} onChange={(e) => setPw(e.target.value)} autoComplete="off" />
        </Field>
      )}
      {/* flexShrink: 0 IS WHAT MAKES THIS SCROLL. The modal is `card modal col`,
          and .col is display:flex — so every child is a flex item with the default
          flex-shrink: 1. Against .modal's max-height:88vh the browser SHRANK this
          list instead of overflowing, and the overflow:hidden that rounds its
          corners then hid the rest: the list was sliced through the middle of a
          row with no scrollbar anywhere. Reported as "I can't scroll through this
          menu". Refusing to shrink lets the modal exceed its cap, which is what
          .modal's own overflow:auto is for. */}
      <div style={{ marginTop: 10, border: '1px solid var(--line)', borderRadius: 8,
                    overflow: 'hidden', flexShrink: 0 }}>
        {ACTIONS.filter((a) => writable || !a.writes).map((a, i) => (
          <button key={a.path} onClick={() => fire(a)}
            disabled={!!busy || (local && overSsh(a)) || (needsPw(a) && !pw.trim())}
            title={local && overSsh(a)
                     ? 'This record is for this machine, and these run over SSH'
                     : (needsPw(a) && !pw.trim() ? 'Enter the host password first' : '')}
            style={{
              display: 'block', width: '100%', textAlign: 'left', background: 'none',
              border: 'none', borderTop: i ? '1px solid var(--line)' : 'none',
              padding: '10px 12px', cursor: busy ? 'default' : 'pointer', font: 'inherit',
              opacity: busy && busy !== a.path ? 0.5 : 1,
            }}>
            <div style={{ fontSize: 13, fontWeight: 600 }}>
              {busy === a.path ? 'Working… ' : ''}{a.label}
            </div>
            <div className="muted" style={{ fontSize: 11.5, marginTop: 2, whiteSpace: 'normal' }}>
              {a.desc}
            </div>
          </button>
        ))}
      </div>
      {/* A LOG, not a spinner. The step lines arrive as the host finishes each one,
          so this is both the progress indicator and the record of what happened. */}
      {(log || liveSteps.length > 0) && (
        <div style={{ marginTop: 10 }}>
          <div className="row" style={{ justifyContent: 'space-between', alignItems: 'center' }}>
            <span className="faint" style={{ fontSize: 11.5 }}>
              {busy ? `Working on ${hv.host || 'this host'}… ` : 'Finished. '}
              {liveSteps.length} step(s) reported
            </span>
            <CopyButton label="Copy log" title="Copy everything the host printed"
                        text={() => log} />
          </div>
          <pre ref={logRef} className="mono" style={{
            marginTop: 4, maxHeight: 220, overflowY: 'auto', fontSize: 11.5, flexShrink: 0,
            background: 'var(--bg-sunken, rgba(0,0,0,.25))', border: '1px solid var(--line)',
            borderRadius: 6, padding: 8, whiteSpace: 'pre-wrap', wordBreak: 'break-word',
          }}>{log || 'Waiting for the host…'}</pre>
        </div>
      )}
      {busy && !log && (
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
