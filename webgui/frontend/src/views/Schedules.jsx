import React, { useEffect, useState } from 'react'
import { api, canWrite } from '../api.js'
import { Field, Modal, useErr } from '../ui.jsx'

const WEEKDAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']
const when = (s) => s.cadence === 'hourly' ? `hourly at :${(s.at || '00:00').slice(3)}`
  : s.cadence === 'weekly' ? `${WEEKDAYS[s.weekday] || 'Mon'} ${s.at}`
    : `daily ${s.at}`

// Recurring runs — a saved run spec (single engine, or a whole pipeline) fired on
// a cadence by the backend scheduler.
export default function Schedules() {
  const [rows, setRows] = useState([])
  const [pipelines, setPipelines] = useState([])
  const [templates, setTemplates] = useState([])
  const [open, setOpen] = useState(false)
  const load = () => api('schedules').then((d) => setRows(d.schedules))
  useEffect(() => {
    load()
    api('pipelines').then((d) => setPipelines(d.pipelines || [])).catch(() => {})
    api('templates').then((d) => setTemplates(d.templates || [])).catch(() => {})
  }, [])
  const writable = canWrite()
  // A pipeline or template schedule stores the ID in `target`. Showing "7" in a
  // column headed Target tells an operator nothing about what fires at 02:00, so
  // resolve it to the name; fall back to the id when the thing has been deleted,
  // which is itself worth seeing.
  const targetLabel = (s) => {
    if (s.kind === 'pipeline') {
      const p = pipelines.find((x) => String(x.id) === String(s.target))
      return p ? p.name : `pipeline #${s.target} (deleted)`
    }
    if (s.kind === 'template') {
      const t = templates.find((x) => String(x.id) === String(s.target))
      return t ? t.name : `job template #${s.target} (deleted)`
    }
    return s.target
  }

  const toggle = async (s) => { await api(`schedules/${s.id}`, { method: 'PATCH', json: { enabled: s.enabled ? 0 : 1 } }); load() }
  const remove = async (s) => { if (confirm(`Delete schedule "${s.name || s.id}"?`)) { await api(`schedules/${s.id}`, { method: 'DELETE' }); load() } }

  return (
    <>
      <h2>Schedules</h2>
      <div className="muted" style={{ marginBottom: 10 }}>Run a pipeline, a job template, a playbook or a Terraform plan automatically on a cadence — the platform launches it for you and records each firing in Runs.</div>
      {writable && <div className="row" style={{ marginBottom: 12 }}><button className="primary" onClick={() => setOpen(true)}>+ New schedule</button></div>}
      {rows.length === 0 ? <div className="muted">No schedules yet.</div> : (
        <table>
          <thead><tr><th>Name</th><th>Runs</th><th>What</th><th>When</th><th>Next run</th><th>Last</th><th></th></tr></thead>
          <tbody>
            {rows.map((s) => (
              <tr key={s.id} style={{ opacity: s.enabled ? 1 : 0.55 }}>
                <td>{s.name || `#${s.id}`}</td>
                <td>{s.kind}</td>
                <td className="muted mono" style={{ fontSize: 12 }}>{targetLabel(s)}</td>
                <td className="muted">{when(s)}</td>
                <td className="muted">{s.enabled && s.next_run ? new Date(s.next_run * 1000).toLocaleString() : '—'}</td>
                <td>{s.last_status ? <span className={'pill ' + (s.last_status === 'error' ? 'failed' : 'ok')}>{s.last_status}</span> : <span className="muted">—</span>}</td>
                <td className="row">
                  {writable && <button className="ghost sm" onClick={() => toggle(s)}>{s.enabled ? 'Pause' : 'Resume'}</button>}
                  {writable && <button className="danger ghost sm" onClick={() => remove(s)}>Delete</button>}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {open && <NewSchedule onClose={() => setOpen(false)} onDone={() => { setOpen(false); load() }} />}
    </>
  )
}

function NewSchedule({ onClose, onDone }) {
  const [projects, setProjects] = useState([]); const [invs, setInvs] = useState([]); const [creds, setCreds] = useState([])
  const [pipelines, setPipelines] = useState([])
  const [templates, setTemplates] = useState([])
  const [name, setName] = useState(''); const [pid, setPid] = useState('')
  // `what` is WHAT TO RUN, which is not the same question as which engine.
  // A pipeline and a job template are not engines -- they are saved things that
  // carry their own engine (or several) -- and listing them under "Engine" meant
  // the only way to find them was to open a dropdown you had no reason to open.
  const [what, setWhat] = useState('ansible'); const [target, setTarget] = useState('site.yml')
  const [pipelineId, setPipelineId] = useState('')
  const [templateId, setTemplateId] = useState('')
  const [inv, setInv] = useState(''); const [cred, setCred] = useState('')
  const [cadence, setCadence] = useState('daily'); const [at, setAt] = useState('02:00'); const [weekday, setWeekday] = useState(0)
  const { wrap, node } = useErr()

  useEffect(() => { api('projects').then((d) => { setProjects(d.projects); if (d.projects[0]) setPid(String(d.projects[0].id)) }) }, [])
  useEffect(() => { api('inventories').then((d) => { setInvs(d.inventories); if (d.inventories[0]) setInv(String(d.inventories[0].id)) }) }, [])
  useEffect(() => { api('credentials').then((d) => setCreds(d.credentials)) }, [])
  useEffect(() => { api('pipelines').then((d) => setPipelines(d.pipelines || [])).catch(() => {}) }, [])
  useEffect(() => { api('templates').then((d) => setTemplates(d.templates || [])).catch(() => {}) }, [])
  useEffect(() => { if (what === 'terraform') setTarget('plan'); else if (what === 'ansible') setTarget('site.yml') }, [what])
  const isPipeline = what === 'pipeline'
  const isTemplate = what === 'template'
  const isSaved = isPipeline || isTemplate          // carries its own engine + wiring
  const needsInv = what === 'ansible'
  // Pipelines and templates belong to a project — offer only this project's.
  const projPipelines = pipelines.filter((p) => String(p.project_id) === String(pid))
  const projTemplates = templates.filter((t) => String(t.project_id) === String(pid))
  useEffect(() => { setPipelineId(projPipelines[0] ? String(projPipelines[0].id) : '') }, [pid, what, pipelines.length])
  // Open on Pipeline when the project HAS one, because that is the thing people
  // came here to schedule and it used to be buried in a dropdown labelled
  // "Engine". Fall back to Playbook when it has none, so the form never opens on
  // a picker that says "build one first" -- the first option being the default
  // only helps if the default can actually run. Only before the operator has
  // chosen: `touched` stops this from fighting them when they switch project.
  const [touched, setTouched] = useState(false)
  useEffect(() => {
    if (touched) return
    setWhat(projPipelines.length ? 'pipeline' : 'ansible')
  }, [pid, pipelines.length, touched])
  useEffect(() => { setTemplateId(projTemplates[0] ? String(projTemplates[0].id) : '') }, [pid, what, templates.length])
  // The same rule the backend enforces on save (unattended_blockers), applied
  // here so the operator is told WHEN THEY PICK rather than by a 400 after they
  // have filled the rest of the form in. A required survey field with no default
  // would stop the launch at 02:00, every night, with nobody there to answer it.
  const chosenTemplate = projTemplates.find((t) => String(t.id) === String(templateId))
  const unanswerable = (chosenTemplate?.survey || [])
    .filter((f) => f.required && !('default' in f))
    .map((f) => f.label || f.var)

  return (
    <Modal title="New schedule" onClose={onClose}>
      <Field label="Name"><input value={name} onChange={(e) => setName(e.target.value)} placeholder="Nightly patch" autoFocus /></Field>
      <Field label="Project">
        <select value={pid} onChange={(e) => setPid(e.target.value)}>
          {projects.length === 0 && <option value="">(create a project first)</option>}
          {projects.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}
        </select>
      </Field>
      <Field label="What to run">
        <select value={what} onChange={(e) => { setTouched(true); setWhat(e.target.value) }}>
          <option value="pipeline">Pipeline — a saved multi-step sequence</option>
          <option value="template">Job template — a saved, named run</option>
          <option value="ansible">Playbook — one Ansible run</option>
          <option value="terraform">Terraform — plan / apply / destroy</option>
        </select>
      </Field>
      {isTemplate ? (
        <Field label="Job template">
          <select value={templateId} onChange={(e) => setTemplateId(e.target.value)}>
            {projTemplates.length === 0 && <option value="">(no job templates for this project — save one first)</option>}
            {projTemplates.map((t) => <option key={t.id} value={t.id}>{t.name} — {t.kind}:{t.target}</option>)}
          </select>
        </Field>
      ) : isPipeline ? (
        <Field label="Pipeline">
          <select value={pipelineId} onChange={(e) => setPipelineId(e.target.value)}>
            {projPipelines.length === 0 && <option value="">(no pipelines for this project — build one first)</option>}
            {projPipelines.map((p) => <option key={p.id} value={p.id}>{p.name} — {p.steps.map((s) => `${s.kind}:${s.target}`).join(' → ')}</option>)}
          </select>
        </Field>
      ) : (
        <Field label={what === 'ansible' ? 'Playbook path' : what === 'terraform' ? 'Action' : 'State'}>
          {what === 'terraform'
            ? <select value={target} onChange={(e) => setTarget(e.target.value)}><option>plan</option><option>apply</option><option>destroy</option></select>
            : <input value={target} onChange={(e) => setTarget(e.target.value)} />}
        </Field>
      )}
      {needsInv && (
        <Field label="Inventory">
          <select value={inv} onChange={(e) => setInv(e.target.value)}>
            {invs.length === 0 && <option value="">(create an inventory first)</option>}
            {invs.map((i) => <option key={i.id} value={i.id}>{i.name}</option>)}
          </select>
        </Field>
      )}
      {!isSaved && (
        <Field label={what === 'terraform' ? 'Cloud/env credential' : 'SSH credential'}>
          <select value={cred} onChange={(e) => setCred(e.target.value)}>
            <option value="">(none)</option>
            {creds.map((c) => <option key={c.id} value={c.id}>{c.name} ({c.kind})</option>)}
          </select>
        </Field>
      )}
      {isPipeline && <div className="faint" style={{ fontSize: 12, marginBottom: 6 }}>Each firing runs the whole saved sequence; inventory and credentials come from the pipeline's steps.</div>}
      {isTemplate && <div className="faint" style={{ fontSize: 12, marginBottom: 6 }}>Each firing launches the template exactly as the console does; inventory, credential and variables come from the template.</div>}
      {isTemplate && unanswerable.length > 0 && (
        <div className="health-banner warn" style={{ fontSize: 12, marginBottom: 8, alignItems: 'flex-start' }}>
          This template asks for {unanswerable.join(', ')} when it is launched, and an
          unattended run has nobody to ask. Give those survey fields a default, or make
          them optional, before scheduling it.
        </div>
      )}
      <Field label="Frequency">
        <select value={cadence} onChange={(e) => setCadence(e.target.value)}>
          <option value="hourly">Hourly</option><option value="daily">Daily</option><option value="weekly">Weekly</option>
        </select>
      </Field>
      <div className="row" style={{ gap: 10 }}>
        {cadence === 'weekly' && (
          <Field label="Day"><select value={weekday} onChange={(e) => setWeekday(Number(e.target.value))}>
            {WEEKDAYS.map((d, i) => <option key={d} value={i}>{d}</option>)}
          </select></Field>
        )}
        <Field label={cadence === 'hourly' ? 'Minute (MM of HH:MM)' : 'Time (HH:MM, local)'}>
          <input value={at} onChange={(e) => setAt(e.target.value)} placeholder="02:00" style={{ width: 110 }} />
        </Field>
      </div>
      {node}
      <button className="primary" onClick={() => wrap(async () => {
        if (!pid) throw new Error('Pick a project (create one first).')
        if (isPipeline && !pipelineId) throw new Error('Pick a pipeline (build one for this project first).')
        if (isTemplate && !templateId) throw new Error('Pick a job template (save one for this project first).')
        if (isTemplate && unanswerable.length) {
          throw new Error(`That template asks for ${unanswerable.join(', ')} at launch, which an unattended run cannot answer.`)
        }
        if (needsInv && !inv) throw new Error('Pick an inventory (create one first).')
        await api('schedules', { method: 'POST', json: {
          name, project_id: Number(pid), kind: what,
          target: isPipeline ? String(pipelineId) : isTemplate ? String(templateId) : target,
          inventory_id: needsInv ? Number(inv) : null,
          credential_id: (!isSaved && cred) ? Number(cred) : null,
          cadence, at, weekday,
        } })
        onDone()
      })}>Create schedule</button>
    </Modal>
  )
}
