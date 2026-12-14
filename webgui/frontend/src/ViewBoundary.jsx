import React from 'react'
import { CopyButton } from './ui.jsx'

// A CRASH IN ONE VIEW MUST NOT TAKE THE CONSOLE WITH IT.
//
// React 18 unmounts the ENTIRE tree when a render throws and nothing catches it.
// SLEP had no error boundary anywhere, so any exception in any view left an empty
// #root: no rail, no nav, no message -- just the themed background. Reported
// twice as "the update killed the slep UI" and "you didn't fix slep ui when
// trying to view runs", and in both cases the console was not broken, one view
// was, and there was no way to tell which or why. Not from the screen, and not
// from a bug report either, because the operator has nothing to send.
//
// So the routed view renders inside this. A throw now costs you that one view and
// says what happened, with the detail attached to a copy button, while the rail
// stays usable so you can navigate away from it. `key` resets it on navigation:
// without that, one crash would leave the error panel up for every view you
// visited afterwards, which looks exactly like the whole console being broken.
export class ViewBoundary extends React.Component {
  constructor(props) {
    super(props)
    this.state = { err: null, stack: '' }
  }

  static getDerivedStateFromError(err) {
    return { err }
  }

  componentDidCatch(err, info) {
    // Keep it in the browser console too: a developer with devtools open should
    // not have to click a button to see a stack.
    console.error('[slep] view crashed:', err, info)   // eslint-disable-line no-console
    this.setState({ stack: (info && info.componentStack) || '' })
  }

  render() {
    if (!this.state.err) return this.props.children
    const err = this.state.err
    const detail = [
      `view: ${this.props.label || 'unknown'}`,
      `build: ${this.props.build || 'unknown'}`,
      `error: ${err && (err.stack || err.message || String(err))}`,
      `component stack:${this.state.stack}`,
    ].join('\n')
    return (
      <div className="viz" style={{ maxWidth: 820 }}>
        <h2 style={{ marginTop: 0 }}>This view stopped</h2>
        <div className="muted" style={{ marginBottom: 12 }}>
          The rest of the console still works — pick another item in the sidebar.
          Everything running on the platform is unaffected; this is the page, not
          the run.
        </div>
        <div className="health-banner crit" style={{ alignItems: 'flex-start', marginBottom: 12 }}>
          <code style={{ fontSize: 12.5, whiteSpace: 'pre-wrap' }}>
            {String((err && (err.message || err)) || 'unknown error')}
          </code>
        </div>
        <div className="row" style={{ gap: 8 }}>
          <CopyButton text={() => detail} label="Copy details" title="Copy the error and component stack" />
          <button className="ghost sm" onClick={() => window.location.reload()}>Reload the console</button>
        </div>
        <details style={{ marginTop: 12 }}>
          <summary className="muted" style={{ cursor: 'pointer', fontSize: 12.5 }}>Technical detail</summary>
          <pre style={{ fontSize: 11.5, whiteSpace: 'pre-wrap', marginTop: 8 }}>{detail}</pre>
        </details>
      </div>
    )
  }
}

export default ViewBoundary
