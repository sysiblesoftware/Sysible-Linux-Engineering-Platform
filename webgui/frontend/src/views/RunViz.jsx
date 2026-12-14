import { CopyButton } from '../ui.jsx'
import React, { useState, useMemo } from 'react'
import {
  TF_COLOR, TF_COMP_ORDER, compKind, machinesOf, machineLabel, sharedOf,
  isDestroy as isTeardown, runGrid, HOLLOW, ENDED_STEP, HOST_COLOR,
} from '../fleet.js'

// AAP-style run visualizations. Each takes the parsed model from runParse.js and
// renders a live, at-a-glance picture of the run: which hosts the playbook is
// reaching and how they're faring (Ansible), what Terraform is about to (or did)
// change. Purely presentational — the parser
// owns all the log-reading.

const STATUS_COLOR = {
  ok: 'var(--ok, #63c869)', changed: 'var(--warn, #e0a83b)', failed: 'var(--err, #e5534b)',
  unreachable: '#c678dd', skipped: '#7d8ca3', pending: '#7d8ca3',
  notrun: '#8b7fd0',   // task never ran — host failed/aborted earlier, or the run ended
}

// A run's status is "failed" the moment ANY target fails — but that alone reads as
// if the whole fleet died when often just one of N hosts broke. Given the
// parsed model, return a precise tally so the pill can say "1/3 failed" instead of a
// blanket "failed". Only Ansible has per-target results; returns null for
// everything else (and when nothing failed — the plain status is clearer there).
export function stageTally(engine, model) {
  if (!model) return null
  if (engine === 'ansible') {
    const hosts = Object.values(model.hosts || {})
    const total = hosts.length
    const failed = hosts.filter((h) => (h.failed || 0) > 0 || (h.unreachable || 0) > 0
      || h.last === 'failed' || h.last === 'unreachable').length
    if (!total || !failed) return null
    return { failed, total, label: `${failed}/${total} failed`, title: `${failed} of ${total} host(s) failed` }
  }
  return null
}

export default function RunViz({ engine, model, seedHosts, status, text }) {
  if (engine === 'terraform') return <TerraformViz model={model} />
  if (engine === 'inventory') return <InventoryViz model={model} />
  if (engine === 'enroll') return <EnrollViz model={model} status={status} text={text} />
  if (engine === 'decom') return <DecomViz model={model} />
  return <AnsibleViz model={model} seedHosts={seedHosts} status={status} text={text} />
}

// The WHOLE run as a stage flow — Terraform → Inventory → Ansible (whatever
// steps were launched) — shown above the per-stage detail. Each node is one step's
// run, coloured by its status, the one you're viewing ringed. Clicking a stage opens
// that step's run, which swaps BOTH the detail viz and the log below to it — so the
// log and steps track the stage you select. Renders nothing for a lone (non-pipeline)
// run. `seq` is the group's runs [{id, kind, target, status}], from /pipelines/runs.
// The Ansible stage used U+23FB POWER SYMBOL, Misc Technical, Unicode 9.0 --
// coverage is patchy and on the reporter's machine it drew as tofu: "Ansible has
// a malformed glyph on slep". U+25B6 reads as run/play, which is what the stage
// is, and comes from Geometric Shapes (U+25xx, Unicode 1.1), which every font
// has.
//
// NOT ALL FOUR ARE FROM THAT BLOCK, despite what this comment used to claim:
// inventory/ansible/enroll are U+25A4/25B6/25C8, but terraform is U+2B22 BLACK
// HEXAGON -- Misc Symbols and Arrows, Unicode 5.1. Geometric Shapes has no
// hexagon. Coverage for U+2B22 is good but not universal, and it has not been
// reported as tofu, so it stands; if it ever is, the fix is the same move.
const STAGE_ICON = { terraform: '⬢', inventory: '▤', ansible: '▶', enroll: '◈' }
const STAGE_COLOR = {
  success: 'var(--ok,#63c869)', failed: 'var(--err,#e5534b)', canceled: '#7d8ca3',
  running: 'var(--warn,#e0a83b)', queued: '#7d8ca3', pending: '#7d8ca3',
}
export function PipelineFlow({ seq, runId, onOpenRun, aligned }) {
  if (!seq || seq.length < 2) return null
  // `aligned` puts each tile on the same track as its column below (see
  // .pipe-flow.aligned). The arrows become a ::before in the gutter there, because
  // as flex siblings they take track width and push every tile off its column.
  return (
    <div className={'pipe-flow' + (aligned ? ' aligned' : '')}>
      {seq.map((s, i) => {
        const col = STAGE_COLOR[s.status] || STAGE_COLOR.pending
        const current = s.id === runId
        const label = (s.kind || '').charAt(0).toUpperCase() + (s.kind || '').slice(1)
        return (
          <React.Fragment key={s.id}>
            <button className={'pipe-stage' + (current ? ' current' : '')} style={{ borderColor: col }}
              title={`${s.kind} · ${s.target} · ${s.status}${current ? ' — viewing' : ' — click to view this stage'}`}
              onClick={() => !current && onOpenRun && onOpenRun(s.id)}>
              <span className="pipe-ico" style={{ color: col }}>{STAGE_ICON[s.kind] || '●'}</span>
              <span className="pipe-body">
                <b>{label}</b>
                <span className="faint mono">{s.target}</span>
              </span>
              <span className={'pipe-dot' + (s.status === 'running' ? ' pulse' : '')} style={{ background: col }} />
            </button>
            {!aligned && i < seq.length - 1 && <span className="pipe-arrow" aria-hidden="true">→</span>}
          </React.Fragment>
        )
      })}
    </div>
  )
}

// The pipeline's auto-inventory pseudo-step: no hosts to reach, it just reads the
// freshly-applied VMs into the project's inventory. Surface the hosts it built and
// the outcome (parsed from the run log) rather than an empty Ansible grid.
function InventoryViz({ model }) {
  const lines = (model.raw || '').split('\n')
  const built = lines.find((l) => l.includes('Built inventory')) || ''
  const failed = lines.find((l) => l.trim().startsWith('!!')) || ''
  return (
    <div style={{ padding: 10 }}>
      <div className="pane-title" style={{ marginTop: 0 }}>Build inventory from VMs</div>
      {failed
        ? <div className="pill failed" style={{ display: 'inline-block' }}>{failed.replace(/^!!\s*/, '')}</div>
        : built
          ? <div style={{ fontSize: 13 }}>✓ {built.trim()}</div>
          : <div className="muted">Reading the applied VMs into this project’s inventory…</div>}
      <div className="faint" style={{ fontSize: 12, marginTop: 10 }}>
        The Ansible steps that follow in this sequence are pointed at the inventory built here.
      </div>
    </div>
  )
}

// The pipeline's 'decom' pseudo-step: take this project's machines back OUT of
// the Controller. Like the inventory step it reaches no hosts and runs no tasks,
// so it reads its summary out of the log rather than being drawn as an Ansible
// play with nothing in it.
function DecomViz({ model }) {
  const lines = (model.raw || '').split('\n')
  const named = lines.filter((l) => l.trim().startsWith('·')).map((l) => l.trim().slice(1).trim())
  const removed = lines.find((l) => l.startsWith('Removed ')) || ''
  const none = lines.find((l) => l.startsWith('Nothing recorded')) || ''
  const failed = lines.find((l) => l.trim().startsWith('!!')) || ''
  const notes = lines.filter((l) => l.trim().startsWith('-- SLEP:')).map((l) => l.trim())
  return (
    <div style={{ padding: 10 }}>
      <div className="pane-title" style={{ marginTop: 0 }}>Decommission — remove from Controller</div>
      {failed
        ? <div className="pill failed" style={{ display: 'inline-block' }}>{failed.replace(/^!!\s*/, '')}</div>
        : none
          ? <div style={{ fontSize: 13 }}>Nothing recorded for this project — nothing to remove.</div>
          : removed
            ? <div style={{ fontSize: 13 }}>✓ {removed.trim()}</div>
            : <div className="muted">Removing this project’s machines from the Controller…</div>}
      {named.length > 0 && (
        <div style={{ marginTop: 8, fontSize: 12.5 }}>
          {named.map((n) => <div key={n} style={{ fontFamily: 'ui-monospace, monospace' }}>{n}</div>)}
        </div>
      )}
      {notes.map((n, i) => <div key={i} className="faint" style={{ fontSize: 12, marginTop: 6 }}>{n}</div>)}
      <div className="faint" style={{ fontSize: 12, marginTop: 10 }}>
        A destroyed machine cannot disenrol itself. Put this before Destroy — after
        one, the destroy has already removed what it destroyed.
      </div>
    </div>
  )
}

// --------------------------------------------------------------- Enroll
// The pipeline's 'enroll' pseudo-step: register the applied VMs into the project's
// Controller. Not an Ansible play — so instead of an ok/changed grid, show one row
// per VM with its ✓/✗ into the Controller and the reason on failure, plus the
// "enrolled X/Y" tally. Reads the model from parseEnroll.
function EnrollViz({ model, status, text }) {
  if (ENDED.has(status) && !(model.hosts || []).length && !(model.errors || []).length
      && !model.done) {
    return <WhyItEnded status={status} text={text} what="it registered anything" />
  }
  const { hosts = [], enrolled, total, controller, errors = [], done } = model
  const allOk = total != null && enrolled === total && total > 0
  const summary = total != null
    ? `${enrolled}/${total} enrolled${controller ? ` → ${controller}` : ''}`
    : (done ? 'nothing enrolled'
      : ENDED.has(status) ? (status === 'canceled' ? 'canceled' : 'stopped')
        : 'enrolling…')
  return (
    <div className="viz">
      <div className="viz-flow-box">
        <div className="flow-head">
          <div className="flow-title">
            <span className="faint">Enroll{controller ? ` · ${controller}` : ' → Controller'}</span>
            <b>{hosts.length ? `${hosts.length} VM(s)`
              : done ? 'Done'
                : ENDED.has(status) ? (status === 'canceled' ? 'Canceled' : 'Stopped')
                  : 'Starting…'}</b>
          </div>
          <div className="spacer" />
          <span className={'pill ' + (total == null ? 'running' : allOk ? 'success' : 'failed')}>{summary}</span>
        </div>
        {hosts.length === 0 && errors.length === 0 && !ENDED.has(status) && (
          <div className="muted" style={{ padding: '6px 2px' }}>
            Registering this project’s VMs into the Controller…
          </div>
        )}
        <div className="enroll-list">
          {hosts.map((h, i) => (
            <div key={i} className="enroll-row" title={h.detail}>
              <span className="enroll-dot" style={{ background: h.ok ? STATUS_COLOR.ok : STATUS_COLOR.failed }} />
              <b className="enroll-name">{h.name || '(host)'}</b>
              {h.ip && <span className="faint mono enroll-ip">{h.ip}</span>}
              <span className={'enroll-detail ' + (h.ok ? 'ok' : 'bad')}>{h.detail}</span>
            </div>
          ))}
        </div>
        {errors.map((e, i) => (
          <div key={'e' + i} className="enroll-err">{e}</div>
        ))}
      </div>
    </div>
  )
}


// ---------------------------------------------------- why a run ended
// A run that has ENDED must never render as "Starting…". That is the state it
// is furthest from, and it is exactly the moment the operator needs a reason.
//
// Reported as: "Why did this fail? I can't see any logs or what happened?" —
// against a step whose pill read Failed while its panel read "Starting…" with
// 0 task(s). These panels were handed only the PARSED model, with no status and
// no log, so when ansible-playbook died before emitting its first task there was
// nothing in the model to render and the panel kept describing a run that had
// been over for minutes. The Enroll panel did the same thing under Canceled,
// down to a badge that still said "enrolling…".
const ENDED = new Set(['failed', 'canceled', 'error'])

// Lines that say something. Ansible's own failure markers first; otherwise the
// tail, because the last thing a dying process writes is usually the reason.
function whyItEnded(text) {
  const lines = String(text || '')
    .replace(/\u001b\[[0-9;]*m/g, '')
    .split('\n').map((l) => l.replace(/\s+$/, '')).filter((l) => l.trim())
  if (!lines.length) return []
  const flagged = lines.filter((l) => /(ERROR!|fatal:|FAILED!|^!!|\[ERROR\]|No such file|not found|Permission denied|unreachable)/i.test(l))
  return (flagged.length ? flagged : lines).slice(-8)
}

function WhyItEnded({ status, text, what }) {
  const lines = whyItEnded(text)
  const verb = status === 'canceled' ? 'Canceled' : 'Failed'
  return (
    <div style={{ padding: '8px 2px' }}>
      <div className={'pill ' + (status === 'canceled' ? 'canceled' : 'failed')}
           style={{ display: 'inline-block' }}>
        {verb} before {what}
      </div>
      {lines.length
        ? <>
            <div className="row" style={{ marginTop: 8, justifyContent: 'flex-end' }}>
              <CopyButton text={() => lines.join('\n')} label="Copy" title="Copy these lines" />
            </div>
            <pre className="log" style={{ marginTop: 4, maxHeight: 220, overflow: 'auto',
                                          whiteSpace: 'pre-wrap' }}>{lines.join('\n')}</pre>
          </>
        : <div className="muted" style={{ marginTop: 8 }}>
            This step wrote nothing to its log. “Show log” has the raw stream.
          </div>}
    </div>
  )
}

// -------------------------------------------------------------- Ansible
function AnsibleViz({ model, seedHosts, status, text }) {
  // Nothing parsed AND the run is over: there is no play to draw, so draw the
  // reason instead of a diagram of a run that never began.
  // ABOVE THE EARLY RETURN BELOW, and deliberately so. A run that ended with
  // nothing parsed returns WhyItEnded before reaching the rest of this function,
  // so a hook placed after it runs on some renders and not others. React calls
  // that "Rendered more hooks than during the previous render" (#310) and
  // unmounts the whole tree -- a blank console, not a blank diagram. The same
  // mistake below App()'s early returns is what took SLEP down after a publish;
  // this one had not fired yet only because a run has to end badly first.
  const nothingRan = !model.tasks && !model.recap && !Object.keys(model.hosts || {}).length
  if (ENDED.has(status) && nothingRan) {
    return <WhyItEnded status={status} text={text} what="any task ran" />
  }
  // Merge live results over any seeded (inventory) hosts so the grid shows every
  // target from the start, filling in as the play reaches them.
  const names = Array.from(new Set([...(seedHosts || []), ...Object.keys(model.hosts)])).sort()
  const hosts = names.map((n) => ({ name: n, ...(model.hosts[n] || { ok: 0, changed: 0, failed: 0, skipped: 0, unreachable: 0, last: 'pending' }) }))
  const recap = model.recap

  return (
    <div className="viz">
      <div className="viz-grid">
        {hosts.map((h) => (
          <div key={h.name} className="viz-host" style={{ borderLeft: `3px solid ${STATUS_COLOR[h.last] || STATUS_COLOR.pending}` }}>
            <div className="row" style={{ justifyContent: 'space-between' }}>
              <b className="mono" style={{ fontSize: 13 }}>{h.name}</b>
              <span className="dot" style={{ background: STATUS_COLOR[h.last] || STATUS_COLOR.pending }} />
            </div>
            <div className="faint" style={{ fontSize: 11.5, marginTop: 4 }}>
              ok {h.ok} · <span style={{ color: STATUS_COLOR.changed }}>changed {h.changed}</span>
              {h.failed ? <> · <span style={{ color: STATUS_COLOR.failed }}>failed {h.failed}</span></> : null}
              {h.unreachable ? <> · <span style={{ color: STATUS_COLOR.unreachable }}>unreachable</span></> : null}
              {h.skipped ? ` · skipped ${h.skipped}` : ''}
            </div>
          </div>
        ))}
      </div>
    </div>
  )
}
const segColor = (st) => (st === 'ok' || st === 'changed') ? STATUS_COLOR.ok
  : st === 'failed' ? STATUS_COLOR.failed
    : st === 'unreachable' ? STATUS_COLOR.unreachable
      : 'var(--line-strong)'
function ServerIcon({ cx, cy }) {
  const w = 26, h = 30, x = cx - w / 2, y = cy - h / 2
  const green = 'var(--green-bright, #63c869)'
  return (
    <g>
      <rect x={x} y={y} width={w} height={h} rx={4}
        fill="var(--panel2, #1b2230)" stroke="var(--accent)" strokeWidth="1.6" />
      {[0, 1, 2].map((i) => {
        const uy = y + 5 + i * 7.5
        return (
          <g key={i}>
            <rect x={x + 3} y={uy} width={w - 6} height={5} rx={1.4} fill="none" stroke="var(--accent)" strokeOpacity="0.5" strokeWidth="1" />
            <circle cx={x + 6} cy={uy + 2.5} r={1.3} fill={green} />
            <line x1={x + 10} y1={uy + 2.5} x2={x + w - 5} y2={uy + 2.5} stroke="var(--accent)" strokeOpacity="0.35" strokeWidth="1" />
          </g>
        )
      })}
    </g>
  )
}

// ------------------------------------------------------------ Terraform
// Terraform resources for a VM build come indexed per machine — libvirt_domain.vm[0],
// libvirt_volume.disk[0], libvirt_cloudinit_disk.ci[0] — so we group by that [N]
// index into "machines" and show each machine building (like the Ansible host grid):
// a SLEP → machines flow up top, then a card per machine with its components' live
// status + elapsed. Resources with no index (networks, resource groups) are shown
// as shared infrastructure.
// The colour table, the machine grouping and the component labels moved to
// fleet.js when the fan-out became one graph for the whole run: the shared graph
// needs them too, and there they are a pure module node can drive, which is how
// they are tested (tests/test_one_graph_for_the_whole_run.py).
const TF_STATUS_COLOR = TF_COLOR

function TerraformViz({ model }) {
  const sum = model.applied || model.plan
  // Is this a destroy? (all-destroy actions, or a plan that only destroys.) Drives
  // the wording so a teardown reads "Destroying…/Destroyed/destroyed" — not "created".
  const isDestroy = isTeardown(model)
  const anyBusy = Object.values(model.resources).some((r) => r.status !== 'planned')
  const label = isDestroy
    ? (model.applied ? 'Destroyed' : model.errored ? 'Error' : model.plan ? (anyBusy ? 'Destroying…' : 'Planned') : 'Working…')
    : (model.applied ? 'Applied' : model.errored ? 'Error' : model.plan ? (anyBusy ? 'Applying…' : 'Planned') : 'Working…')

  // The machines, grouped by fleet.js so the shared graph above and this grid
  // below can never disagree about what a machine is or what it is called.
  const mlist = machinesOf(model)
  const shared = sharedOf(model)
  const mlabel = machineLabel
  // The SAME order the grid above uses. This was a second copy of that object,
  // so the columns and these cards were free to disagree about what happens
  // first -- and when the order was wrong, it was wrong in two places.
  const compOrder = TF_COMP_ORDER
  const sortComps = (cs) => [...cs].sort((a, b) => (compOrder[a.kind] ?? 5) - (compOrder[b.kind] ?? 5))

  return (
    <div className="viz">
      <div className="viz-head">
        <div style={{ fontWeight: 600 }}>{label}</div>
        <div className="spacer" />
        {mlist.length > 0 && <span className="faint" style={{ fontSize: 12 }}>{mlist.length} machine(s)</span>}
        {sum && (
          <div className="row" style={{ gap: 10, fontSize: 13 }}>
            <span style={{ color: 'var(--ok,#63c869)' }}>+{sum.add}</span>
            <span style={{ color: 'var(--warn,#e0a83b)' }}>~{sum.change}</span>
            <span style={{ color: 'var(--err,#e5534b)' }}>-{sum.destroy}</span>
          </div>
        )}
      </div>

      {Object.keys(model.resources).length === 0
        ? <div className="muted" style={{ padding: 8 }}>Planning… no resource changes detected yet.</div>
        : (
          <>
            <div className="viz-grid">
              {mlist.map((m) => {
                const col = TF_STATUS_COLOR[m.status]
                const busy = m.comps.find((c) => c.status === 'in-progress')
                return (
                  <div key={m.key} className="viz-host" style={{ borderLeft: `3px solid ${col}` }}>
                    <div className="row" style={{ justifyContent: 'space-between' }}>
                      <b className="mono" style={{ fontSize: 13 }}>{mlabel(m)}</b>
                      {m.status === 'in-progress'
                        ? <span className="dot pulse" style={{ background: col }} />
                        : <span className="dot" style={{ background: col }} />}
                    </div>
                    <div style={{ marginTop: 6, display: 'flex', flexDirection: 'column', gap: 3 }}>
                      {sortComps(m.comps).map((c) => (
                        <div key={c.addr} className="row" style={{ gap: 6, fontSize: 11.5 }}>
                          <span className="dot" style={{ background: TF_STATUS_COLOR[c.status], width: 7, height: 7 }} />
                          <span style={{ minWidth: 66 }}>{c.kind}</span>
                          <span className="faint">
                            {c.status === 'complete' ? (c.took ? `${isDestroy ? 'removed' : 'done'} in ${c.took}` : (isDestroy ? 'removed' : 'done'))
                              : c.status === 'in-progress' ? (isDestroy ? (c.elapsed ? `destroying… ${c.elapsed}` : 'destroying…') : (c.elapsed ? `building… ${c.elapsed}` : 'building…'))
                                : c.status === 'error' ? 'error' : 'planned'}
                          </span>
                        </div>
                      ))}
                    </div>
                    {!isDestroy && busy && busy.kind === 'disk' && <div className="faint" style={{ fontSize: 10.5, marginTop: 4 }}>disk is slow while the base image is copied</div>}
                  </div>
                )
              })}
            </div>

            {shared.length > 0 && (
              <>
                <div className="pane-title" style={{ marginTop: 10 }}>Shared infrastructure</div>
                <div className="viz-grid">
                  {shared.map((r) => (
                    <div key={r.addr} className="viz-host" style={{ borderLeft: `3px solid ${TF_STATUS_COLOR[r.status]}` }}>
                      <div className="row" style={{ justifyContent: 'space-between' }}>
                        <b className="mono" style={{ fontSize: 12 }}>{r.kind}</b>
                        <span className={'dot' + (r.status === 'in-progress' ? ' pulse' : '')} style={{ background: TF_STATUS_COLOR[r.status] }} />
                      </div>
                      <div className="faint" style={{ fontSize: 11, marginTop: 3 }}>{r.addr}</div>
                    </div>
                  ))}
                </div>
              </>
            )}
          </>
        )}
    </div>
  )
}
export function RunGrid({ stages, seedHosts = [], selectedStep = '', selectedIndex = -1, status = '' }) {
  const [zoom, setZoom] = useState(1)
  const nudge = (d) => setZoom((z) => Math.min(3, Math.max(0.5, Math.round((z + d) * 10) / 10)))
  const grid = useMemo(() => runGrid(stages, seedHosts), [stages, seedHosts])
  const { cols, rows } = grid
  // ONLY when there is no pipeline at all. NOT when there are no machines yet.
  //
  // `rows` comes from the machines, and for the first seconds of a run there are
  // none: Terraform has not printed a resource name the parser can read, and
  // seedHosts arrives from a separate inventory fetch that a terraform-first run
  // may not even have an inventory_id for. Returning null on an empty fleet meant
  // the whole graphic was absent for about ten seconds after launch and then
  // appeared -- reported as "the graphic is not showing up for about 10 seconds
  // into the run".
  //
  // The run's SHAPE is known the moment it is launched, so draw it immediately:
  // the step columns are real from the first render and the machines fill in
  // underneath as they are created. An empty fleet is a state to show, not a
  // reason to show nothing.
  if (!cols.length) return null
  const waiting = rows.length === 0

  // Every row is a machine again -- base images are reported on the machines
  // waiting for them, not as rows of their own.
  const n = rows.length
  const m = cols.length
  // A label rotated to vertical occupies its FONT HEIGHT horizontally, not its
  // length -- so it fits columns an angled label could not, and the cutoff that
  // hid every label past 18 columns was measuring the wrong thing. A run with
  // two Terraform steps and eleven tasks is 19 columns and used to go blank.
  const dense = m > 60
  const labelPx = m > 30 ? 9 : 10.5
  const dotGap = m > 60 ? 8 : m > 30 ? 11 : dense ? 15 : 24
  const dotR = m > 60 ? 2.6 : m > 30 ? 3.2 : 4.5
  const rowH = n > 40 ? 15 : n > 20 ? 20 : 26
  const maxLabel = 26
  const trunc = (s) => (s.length > maxLabel ? s.slice(0, maxLabel - 1) + '…' : s)
  const longest = dense ? 0
    : Math.min(maxLabel, Math.max(6, ...cols.map((c) => c.label.length)))
  // Two header bands: the angled per-column labels, and above them the STEP
  // names spanning their own columns -- without that band a reader cannot tell
  // where Terraform stops and Ansible starts.
  const groupH = 18
  // Vertical labels stand as tall as they are long: ~5.9px per character at
  // 10.5px, plus a little air under the step band. At -40 this was longest*4.2,
  // which is the height of a label leaning over, not of one standing up.
  const headerH = (dense ? 10 : Math.round(16 + longest * (labelPx * 0.56))) + groupH
  const bodyH = Math.max(84, (n || 1) * rowH + 18)
  const H = headerH + bodyH
  const cx = 46, cy = headerH + bodyH / 2, ex = 150
  const dotsX = ex + 20
  const lastDotX = dotsX + (m - 1) * dotGap
  const nameX = lastDotX + 16
  const W = nameX + 160 + Math.round(longest * 3)
  const step = n > 1 ? (bodyH - 26) / (n - 1) : 0
  const rowY = (i) => (n > 1 ? headerH + 13 + i * step : cy)
  const colX = (j) => dotsX + j * dotGap

  // Where each step's columns begin and end, for the band and the dividers.
  const groups = []
  cols.forEach((c, j) => {
    const last = groups[groups.length - 1]
    if (last && last.group === c.group && last.stageIndex === c.stageIndex) last.end = j
    else groups.push({ group: c.group, stageIndex: c.stageIndex, start: j, end: j })
  })
  // A PIPELINE CAN RUN THE SAME ENGINE TWICE, and a run that builds then
  // rebuilds has two steps both called "Terraform" over two identical sets of
  // columns. Numbering them is the difference between "which Terraform is
  // this" and a graphic you cannot read. Only names that actually repeat are
  // numbered, so the common one-of-each run is left alone.
  const seen = {}
  groups.forEach((g) => { seen[g.group] = (seen[g.group] || 0) + 1 })
  const nth = {}
  groups.forEach((g) => {
    if (seen[g.group] > 1) {
      nth[g.group] = (nth[g.group] || 0) + 1
      g.title = `${g.group} ${nth[g.group]}`
    } else g.title = g.group
  })
  // DOES THIS STEP'S NAME APPEAR ANYWHERE ELSE? A one-column step used to be
  // left to its own angled column label, which is right for Inventory and
  // Enroll -- that label IS the step's name. It is wrong for Ansible, whose
  // columns are TASK names: a step with one task parsed so far drew a column
  // reading "Find a usable Python, ins…" and nothing on the graphic said
  // "Ansible" at all. Reported as "there's nothing for ansible yet" when the
  // step had in fact already run a task on six machines.
  groups.forEach((g) => {
    g.wants = g.end > g.start || dense || (cols[g.start] || {}).label !== g.group
  })
  // ROOM TO SAY IT. A one-column band is ~24px, which truncates "Ansible" to
  // "Ans…". But a neighbour that draws no band label leaves its own strip of
  // the title row empty, so this band may use it. Bounded by the NEAREST
  // labelled neighbour on each side, and taken symmetrically because the title
  // is centre-anchored -- so a band can never reach over one that is drawn.
  const labelled = groups.filter((g) => g.wants)
  labelled.forEach((g, i) => {
    const prev = labelled[i - 1], next = labelled[i + 1]
    const leftFree = prev ? (g.start - prev.end - 1) * dotGap : g.start * dotGap
    const rightFree = next ? (next.start - g.end - 1) * dotGap
      : (cols.length - 1 - g.end) * dotGap
    g.room = (colX(g.end) - colX(g.start)) + dotGap + 2 * Math.max(0, Math.min(leftFree, rightFree))
  })

  // WHAT IS RUNNING, IN WORDS. The dots say it per host; nothing said it once,
  // and "I'm not sure what step it's on" is what the graphic was for.
  let nowAt = null
  for (let j = 0; j < cols.length && !nowAt; j++) {
    const n = rows.filter((r) => r.cells[j] && r.cells[j].busy).length
    if (n) {
      const g = groups.find((x) => j >= x.start && j <= x.end)
      nowAt = { label: cols[j].label, group: (g && g.title) || cols[j].group, n }
    }
  }

  return (
    <div className="viz">
      <div className="viz-flow-box">
        <div className="flow-head">
          <div className="flow-title">
            <span className="faint">RUN</span>
            <b>{waiting ? `${groups.length} step(s)`
              : `${n} machine(s) · ${groups.length} step(s)`}</b>
            {nowAt && (
              <span className="flow-now" title={`${nowAt.n} machine(s) in this step right now`}>
                <i /> {nowAt.group} › {nowAt.label}
              </span>
            )}
          </div>
          <div className="spacer" />
          <div className="zoom-ctl">
            <button className="ghost sm" title="Zoom out" onClick={() => nudge(-0.2)}>&minus;</button>
            <button className="ghost sm" title="Reset zoom" onClick={() => setZoom(1)}>{Math.round(zoom * 100)}%</button>
            <button className="ghost sm" title="Zoom in" onClick={() => nudge(0.2)}>+</button>
          </div>
        </div>
        <div className="flow-legend faint">
          <span><i style={{ background: STATUS_COLOR.ok }} />done</span>
          <span><i style={{ background: STATUS_COLOR.changed }} />changed</span>
          <span><i className="ring" style={{ borderColor: STATUS_COLOR.changed }} />running now</span>
          <span><i style={{ background: STATUS_COLOR.failed }} />failed</span>
          <span><i style={{ background: STATUS_COLOR.unreachable }} />unreachable</span>
          <span><i style={{ background: '#7d8ca3' }} />not yet</span>
          <span><i style={{ background: 'transparent', border: `2px solid ${STATUS_COLOR.ok}` }} />no change</span>
          <span><i style={{ background: 'transparent', border: `2px solid ${STATUS_COLOR.notrun}` }} />didn&rsquo;t run</span>
          {/* The hollow grey dot had no entry at all, and it is exactly the one
              that prompts the question: a destroy of a group whose VMs were
              never built shows it on every column but cloud-init. */}
          <span><i style={{ background: 'transparent', border: `2px solid ${HOST_COLOR.absent}` }} />not part of this machine</span>
          <span className="faint">&mdash; hover a dot for the step&rsquo;s own word</span>
        </div>
        <div className="flow-resize flow-fit">
          <div style={{ overflow: 'auto', height: '100%' }}>
            <svg className="viz-flow fleet-svg" width={Math.round(W * zoom)} height={Math.round(H * zoom)}
                 viewBox={`0 0 ${W} ${H}`} preserveAspectRatio="xMinYMid meet">
              {/* step band: name + extent, and a divider before each step after the first */}
              {groups.map((g, gi) => {
                const x0 = colX(g.start), x1 = colX(g.end)
                // BY INDEX. Matching on the name lit up BOTH Terraform steps
                // of a two-Terraform run at once, so the one marker that says
                // "you are looking at this step" could not point at one.
                const on = selectedIndex >= 0
                  ? g.stageIndex === selectedIndex
                  : (selectedStep && g.group === selectedStep)
                return (
                  <g key={'g' + gi}>
                    {gi > 0 && (
                      <line x1={x0 - dotGap / 2} y1={groupH - 4} x2={x0 - dotGap / 2} y2={H - 8}
                            stroke="var(--line-strong)" strokeOpacity="0.55" strokeWidth="1" />
                    )}
                    {/* A RULE, NOT A WASH. The selected step is marked by a bright
                        bar over its columns -- which reads as deliberate at any
                        zoom and over any background -- instead of a translucent
                        slab across the whole plot, which looked like the graphic
                        had discoloured and dimmed the labels drawn inside it. */}
                    {on && (
                      <rect x={x0 - dotGap / 2} y={groupH - 3} width={(x1 - x0) + dotGap}
                            height={2.5} rx={1.25} fill="var(--accent)" />
                    )}
                    {/* A step gets a band label unless its own column already
                        says the same word -- see g.wants. Printing both put
                        "Terraform" and "Inventory" on top of each other 24px
                        apart, but suppressing it by column COUNT hid the name
                        of every Ansible step with one task parsed. */}
                    {g.wants && (() => {
                      // SHRINK, THEN TRUNCATE. Numbering a repeated step made
                      // these titles wider than the columns they sit over, and
                      // two neighbouring ones overlapped into "TerraformTerraform 2".
                      // The full name is always on the tooltip.
                      const room = g.room
                      const fs = room < g.title.length * 5.9 ? 9 : 10.5
                      const fit = Math.max(3, Math.floor(room / (fs * 0.56)))
                      const shown = g.title.length > fit
                        ? g.title.slice(0, fit - 1) + '\u2026' : g.title
                      return (
                        <text x={(x0 + x1) / 2} y={12} fontSize={fs} textAnchor="middle"
                              fill={on ? 'var(--accent)' : 'var(--muted)'}
                              fontWeight={on ? 700 : 500}>{shown}
                          <title>{g.title}</title>
                        </text>
                      )
                    })()}
                  </g>
                )
              })}
              {/* per-column labels, angled, unless there are too many to read */}
              {!dense && cols.map((c, j) => (
                <g key={'h' + j}>
                  <line x1={colX(j)} y1={headerH - 6} x2={colX(j)} y2={H - 8}
                        stroke="var(--line)" strokeOpacity="0.5" strokeWidth="1" />
                  {/* STRAIGHT UP, anchored at the end, so a label sits exactly
                      over the column it names and drifts sideways by nothing.
                      At -40 it began at its column and ran up and to the RIGHT,
                      so the words sat over the NEXT column's dots -- reported
                      as "the graphic doesn't line up with the steps". Ending
                      the text on its column instead just moved the drift to the
                      left, where a long task name reaches into the machine
                      node. Any angle but vertical trades one ambiguity for
                      another; at -90 there is no horizontal component to get
                      wrong. */}
                  {/* anchor START with rotate(-90): the text runs UP from the
                      column. With anchor END the same rotation sends it DOWN,
                      straight over the dots. */}
                  <text x={colX(j)} y={headerH - 8} fontSize={labelPx} textAnchor="start"
                        fill={c.kind === 'stage'
                          ? ((selectedIndex >= 0 ? c.stageIndex === selectedIndex
                              : selectedStep === c.group)
                             ? 'var(--accent)' : 'var(--text)')
                          : 'var(--muted)'}
                        fontWeight={c.kind === 'stage' ? 600 : 400}
                        transform={`rotate(-90 ${colX(j)} ${headerH - 8})`}>{trunc(c.label)}
                    <title>{`${c.group} · ${c.label}`}</title>
                  </text>
                </g>
              ))}
              {dense && <text x={dotsX} y={groupH + 8} fontSize="10.5" fill="var(--faint)">{m} columns &mdash; hover a dot for its step and name</text>}
              <g>
                <rect x={cx - 15} y={cy - 14} width={30} height={28} rx={6}
                      fill="none" stroke="var(--ok,#63c869)" strokeWidth="1.6" />
                {[0, 1, 2].map((k) => (
                  <g key={k}>
                    <rect x={cx - 9} y={cy - 9 + k * 7} width={18} height={4} rx={1.4} fill="var(--ok,#63c869)" fillOpacity="0.75" />
                  </g>
                ))}
              </g>
              {waiting && (
                // Sits WHERE THE FIRST MACHINE WOULD: x=ex is the machine node's own
                // x and cy is the server icon's own y, so it reads as "the machines
                // belong here" instead of floating above and right of everything.
                //
                // var(--muted) and a literal fallback, NOT var(--text-faint): that
                // variable does not exist. An unknown var() with no fallback makes
                // SVG fill revert to its INITIAL value, which is black -- legible on
                // the light theme and all but invisible on the dark one, which is
                // exactly how it was reported.
                <text x={ex} y={cy} dominantBaseline="middle" fontSize="12"
                      fill="var(--muted,#9aa7bd)">
                  {ENDED_STEP.has(status)
                    ? 'no machines in this run'
                    : 'waiting for the first machine\u2026'}
                </text>
              )}
              {rows.map((r, i) => {
                const y = rowY(i)
                const first = r.cells[0]
                return (
                  <g key={r.name}>
                    <path d={`M ${cx + 15} ${cy} C ${(cx + ex) / 2} ${cy}, ${(cx + ex) / 2} ${y}, ${ex - 6} ${y}`}
                          fill="none" stroke={first.color} strokeWidth="1.8" strokeOpacity="0.8" />
                    <circle cx={ex} cy={y} r={4} fill={first.color} />
                    {r.cells.map((cell, j) => {
                      if (j === 0) return null
                      const prev = r.cells[j - 1]
                      return (
                        <line key={'s' + j} x1={colX(j - 1)} y1={y} x2={colX(j)} y2={y}
                              stroke={segColor(prev.status)} strokeWidth="1.8" strokeOpacity="0.8" />
                      )
                    })}
                    {/* RUNNING NOW. `busy` has been computed per cell for as
                        long as fleet.js has existed and was never drawn, so a
                        step in progress and a step that finished having changed
                        something were the same amber dot -- which is what made
                        the graphic unreadable while a run was live. A pulsing
                        ring, because colour alone was already spent. */}
                    {r.cells.map((cell, j) => (cell.busy ? (
                      <circle key={'b' + j} cx={colX(j)} cy={y} r={dotR + 2}
                              fill="none" stroke={cell.color} strokeWidth="1.5">
                        <animate attributeName="r" dur="1.4s" repeatCount="indefinite"
                                 values={`${dotR + 1.5};${dotR + 5};${dotR + 1.5}`} />
                        <animate attributeName="stroke-opacity" dur="1.4s"
                                 repeatCount="indefinite" values="0.95;0.1;0.95" />
                      </circle>
                    ) : null))}
                    {r.cells.map((cell, j) => (
                      <circle key={'c' + j} cx={colX(j)} cy={y} r={dotR}
                              fill={HOLLOW.has(cell.status) ? 'transparent' : cell.color}
                              stroke={HOLLOW.has(cell.status) ? cell.color : 'none'}
                              strokeWidth={HOLLOW.has(cell.status) ? 2 : 0}>
                        {/* One template string, not several children: React logs a
                            dev warning for a multi-child <title> and asks for exactly
                            this form. A real browser renders both forms correctly
                            (checked, React 18.3.1), so the tooltip was never broken --
                            this is to keep the dev console quiet. */}
                        <title>{`${cell.step} · ${cell.label}: ${cell.word}`
                          + (cell.busy ? ' — running now' : '')
                          + (cell.detail ? ` (${cell.detail})` : '')}</title>
                      </circle>
                    ))}
                    <text x={nameX} y={y + 4} fontSize="12.5" fill="var(--text)"
                          fontFamily="ui-monospace, SFMono-Regular, Menlo, monospace">{r.name}</text>
                  </g>
                )
              })}
            </svg>
          </div>
        </div>
      </div>
    </div>
  )
}
