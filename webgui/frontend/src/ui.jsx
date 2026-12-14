import React, { useState } from 'react'

export function Field({ label, children }) {
  return (<label className="fld">{label}{children}</label>)
}

// A simple modal with its own error line. Pass `wide` for a roomier dialog
// (e.g. the two-pane task palette).
export function Modal({ title, onClose, children, wide }) {
  return (
    <div className="modal-bg" onMouseDown={(e) => { if (e.target === e.currentTarget) onClose() }}>
      <div className={'card modal col' + (wide ? ' wide' : '')}>
        <h2 style={{ margin: 0 }}>{title}</h2>
        {children}
      </div>
    </div>
  )
}

// A secret -- or a REFERENCE to one, which is not the same thing.
//
// Reported as: "there's no way to save the sudo password and if I use
// secrets.sudo it **** stars it out so I can't see what I'm typing".
//
// Masking `secrets.sudo` was never protecting anything. It is the NAME of a
// secret, not the secret: the whole point of typing it instead of the password
// is that it is safe to have on screen, and it is the one thing you must be able
// to read to check you typed it right. Masking a pointer costs the operator
// their only way to verify it and protects nobody.
//
// So a reference shows in clear by default and a literal password does not --
// with a toggle either way, because the person typing a real password is also
// the person who needs to find out whether caps lock is on.
export const SECRET_REF = /^(secrets|vault)\./i

export function isSecretRef(v) {
  return SECRET_REF.test(String(v || '').trim())
}

export function SecretInput({ value, onChange, placeholder, autoFocus, ...rest }) {
  // null means "follow the default for what this looks like"; true/false is the
  // operator having said otherwise, which must stick even as they keep typing.
  const [override, setOverride] = useState(null)
  const visible = override === null ? isSecretRef(value) : override
  return (
    <span className="row" style={{ gap: 6, flex: 1 }}>
      <input
        type={visible ? 'text' : 'password'}
        value={value}
        autoComplete="new-password"
        spellCheck={false}
        autoFocus={autoFocus}
        placeholder={placeholder}
        onChange={onChange}
        style={{ flex: 1 }}
        {...rest}
      />
      <button type="button" className="ghost sm" style={{ whiteSpace: 'nowrap' }}
        title={visible ? 'Hide this value' : 'Show this value'}
        aria-label={visible ? 'Hide this value' : 'Show this value'}
        onClick={() => setOverride(!visible)}>{visible ? 'Hide' : 'Show'}</button>
    </span>
  )
}

export function useErr() {
  const [err, setErr] = useState('')
  const wrap = async (fn) => { setErr(''); try { await fn() } catch (e) { setErr(e.message) } }
  return { err, setErr, wrap, node: <div className="err">{err}</div> }
}

// Copy whatever is on screen. "I should be able to copy logs from ANYWHERE in the
// platforms" -- a log you can only read is a log you retype into a bug report, and
// selecting text inside a pane that is still streaming and auto-scrolling loses the
// selection every time a line arrives.
//
// `text` may be a function, so a long log is only materialised when the button is
// actually pressed rather than on every render of a streaming pane.
//
// navigator.clipboard needs a secure context; SLEP is served over TLS, but a plain
// -http deployment or an old browser would make it undefined. Falling back to a
// hidden textarea + execCommand keeps the button honest there instead of silently
// doing nothing, and the label says which happened.
export function CopyButton({ text, label = 'Copy', title = 'Copy to the clipboard', className = 'ghost sm' }) {
  const [state, setState] = React.useState('')   // '' | 'ok' | 'fail'
  const copy = async () => {
    const s = typeof text === 'function' ? text() : (text || '')
    if (!s) { setState('fail'); setTimeout(() => setState(''), 1500); return }
    let ok = false
    try {
      await navigator.clipboard.writeText(s)
      ok = true
    } catch {
      try {
        const ta = document.createElement('textarea')
        ta.value = s
        ta.setAttribute('readonly', '')
        ta.style.position = 'fixed'; ta.style.top = '-1000px'; ta.style.opacity = '0'
        document.body.appendChild(ta)
        ta.select(); ta.setSelectionRange(0, s.length)
        ok = document.execCommand('copy')
        document.body.removeChild(ta)
      } catch { ok = false }
    }
    setState(ok ? 'ok' : 'fail')
    setTimeout(() => setState(''), 1500)
  }
  return (
    <button type="button" className={className} onClick={copy}
      title={state === 'fail' ? 'Could not reach the clipboard — select the text and copy it by hand' : title}>
      {state === 'ok' ? '✓ Copied' : state === 'fail' ? '✗ Blocked' : label}
    </button>
  )
}
