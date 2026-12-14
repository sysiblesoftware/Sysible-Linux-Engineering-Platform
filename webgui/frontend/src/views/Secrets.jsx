import React, { useEffect, useState } from 'react'
import { api } from '../api.js'
import { Field, Modal, useErr } from '../ui.jsx'

// The secrets vault: encrypted at rest, referenced from playbooks as
// {{ secrets.NAME }}. Values are never returned to the browser once saved.
export default function Vault() {
  const [secrets, setSecrets] = useState([])
  const [open, setOpen] = useState(false)
  const load = () => api('vault').then((d) => setSecrets(d.secrets))
  useEffect(() => { load() }, [])

  return (
    <>
      <h2>Secrets</h2>
      <div className="muted" style={{ marginBottom: 10 }}>
        Named <b>values</b> your playbooks and states read as <span className="mono">{'{{ secrets.NAME }}'}</span> —
        encrypted at rest, injected into runs, never shown again after you save them. (For login accounts SLEP
        connects with, use <b>Credentials</b>.)
      </div>
      <div className="row" style={{ marginBottom: 12 }}>
        <button className="primary" onClick={() => setOpen(true)}>+ Add secret</button>
      </div>
      {secrets.length === 0 ? <div className="muted">No secrets yet. Add one, then reference it in a playbook as <span className="mono">{'{{ secrets.NAME }}'}</span>.</div> : (
        <table>
          <thead><tr><th>Name</th><th>Reference</th><th>Added</th><th></th></tr></thead>
          <tbody>
            {secrets.map((s) => (
              <tr key={s.id}>
                <td>{s.name}</td>
                <td className="mono muted">{'{{ secrets.' + s.name + ' }}'}</td>
                <td className="muted">{s.created ? new Date(s.created * 1000).toLocaleString() : ''}</td>
                <td><button className="danger ghost sm" onClick={async () => { if (confirm('Delete secret ' + s.name + '?')) { await api('vault/' + s.id, { method: 'DELETE' }); load() } }}>Delete</button></td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {open && <AddSecret onClose={() => setOpen(false)} onDone={() => { setOpen(false); load() }} />}
    </>
  )
}

// A SECRET NAME IS A VARIABLE NAME, and the form used to let you type one that
// could never work. Asked directly: "does this name have to be underscored if
// it's two or more words". It does -- `{{ secrets.sudo password }}` is not an
// expression, it is `secrets.sudo` followed by a stray word -- and every resolver
// in the backend matches [A-Za-z0-9_.-]+, so a space cannot be referenced from
// anywhere.
//
// The backend already refuses it (^[A-Za-z_][A-Za-z0-9_]*$). What it could not do
// is stop the form ENDORSING the mistake first: the preview rendered
// "{{ secrets.sudo password }}" in the same confident mono as a valid one, and the
// only correction arrived as a 400 after pressing Save. So the rule is stated
// where the name is typed, the preview says when it cannot be used, and Save is
// held until it can.
const VAR_RE = /^[A-Za-z_][A-Za-z0-9_]*$/

// The same spelling the operator almost certainly meant, offered rather than
// imposed: silently rewriting what someone typed into a name they then cannot
// find is its own small betrayal.
const suggestVarName = (s) => (s || '').trim().replace(/[^A-Za-z0-9_]+/g, '_')
  .replace(/^_+|_+$/g, '').replace(/^(?=\d)/, 'v_')

function AddSecret({ onClose, onDone }) {
  const [name, setName] = useState('')
  const [value, setValue] = useState('')
  const { wrap, node } = useErr()
  const ok = VAR_RE.test(name)
  const suggestion = !ok && name.trim() ? suggestVarName(name) : ''
  return (
    <Modal title="Add secret" onClose={onClose}>
      <Field label="Name (variable)"><input value={name} onChange={(e) => setName(e.target.value)} autoFocus placeholder="e.g. db_password" /></Field>
      <div className="faint" style={{ fontSize: 11.5, marginTop: -4 }}>
        One word: letters, digits and underscores, not starting with a digit. Two words
        need an underscore — <span className="mono">sudo_password</span>, not
        <span className="mono"> sudo password</span>.
      </div>
      <Field label="Value"><textarea rows={4} value={value} onChange={(e) => setValue(e.target.value)} placeholder="the secret value" /></Field>
      {ok ? (
        <div className="muted">Referenced in playbooks as <span className="mono">{'{{ secrets.' + name + ' }}'}</span>. Encrypted at rest; you won’t see it again.</div>
      ) : name.trim() ? (
        <div style={{ color: 'var(--danger)', fontSize: 12.5 }}>
          <span className="mono">{name}</span> cannot be referenced from a playbook.
          {suggestion && (
            <> Use <button className="ghost sm" style={{ padding: '0 6px' }}
                           onClick={() => setName(suggestion)}>
                 <span className="mono">{suggestion}</span>
               </button> instead?</>
          )}
        </div>
      ) : (
        <div className="muted">Referenced in playbooks as <span className="mono">{'{{ secrets.NAME }}'}</span>. Encrypted at rest; you won’t see it again.</div>
      )}
      {node}
      <button className="primary" disabled={!ok || !value}
        title={!name.trim() ? 'A name is required'
               : (!ok ? 'The name must be a single variable-safe word'
                      : (!value ? 'A value is required' : ''))}
        onClick={() => wrap(async () => { await api('vault', { method: 'POST', json: { name, value } }); onDone() })}>Save</button>
    </Modal>
  )
}
