// ONE GRAPH FOR THE WHOLE RUN.
//
// The machine fan-out used to live inside the Terraform step, so the picture of
// the fleet existed for exactly as long as Terraform was the step you were
// looking at. The moment the sequence moved on to building the inventory,
// configuring the machines and enrolling them, the four machines vanished and
// each later step drew something of its own in its own shape. Reported as:
//
//     "This graph should be applied to all steps in the pipeline and be unified"
//
// So the fleet is computed from the WHOLE sequence and drawn once. The nodes stay
// put from the first step to the last; what changes as you select a step is what
// each node SAYS -- and it says it in that step's own words, which is the other
// half of the request: Terraform still says created/building/planned, Ansible
// still says ok/changed/failed/unreachable. The legend follows the step.
//
// PURE AND REACT-FREE, deliberately. This project has no JavaScript test runner,
// and adding one to test a graph is the wrong trade; a module with no imports can
// be driven by node directly, which is what tests/test_one_graph_for_the_whole_run.py
// does. Everything here is a function of (engine, model) with no state.

// ------------------------------------------------------------------ shared
// Colours. These are the values the visualizations already used, kept identical
// so the change is in WHAT is drawn, not in how it looks.
export const TF_COLOR = {
  complete: 'var(--ok,#63c869)', 'in-progress': 'var(--warn,#e0a83b)',
  planned: '#7d8ca3', error: 'var(--err,#e5534b)',
}
export const HOST_COLOR = {
  ok: 'var(--ok,#63c869)', changed: 'var(--warn,#e0a83b)', failed: 'var(--err,#e5534b)',
  unreachable: '#c678dd', skipped: '#7d8ca3', pending: '#7d8ca3', notrun: '#8b7fd0',
  // "no change" is a SUCCESS -- the step finished and this machine already
  // matched -- so it takes the ok colour, drawn hollow. It must not reuse the
  // pending grey: that is the exact confusion being fixed, and a new state in
  // the same colour as the old one is no fix at all.
  nochange: 'var(--ok,#63c869)',
  // A machine this step never had a component of -- not pending, not failed.
  // DELIBERATELY NOT the pending grey (#7d8ca3): a new state drawn in the old
  // state's colour is the same indistinguishable dot with a different name
  // behind it, which is the whole complaint the "no change" state came from.
  // Dimmer than every live state, and drawn hollow.
  absent: 'var(--line-strong,#33405a)',
}

// States drawn as a ring rather than a filled dot: nothing HAPPENED to this
// machine at this step. The colour then says why -- green because that was fine,
// purple because the step never reached it.
export const HOLLOW = new Set(['nochange', 'notrun', 'absent'])

// Friendly component label from a resource address.
export function compKind(addr) {
  const type = (addr.split('.')[0] || '').toLowerCase()
  if (type.includes('domain') || type.includes('instance') || type.includes('droplet') || (type.includes('virtual_machine') && !type.includes('interface'))) return 'machine'
  if (type.includes('cloudinit') || type.includes('cloud_init')) return 'cloud-init'
  if (type.includes('volume') || type.includes('disk')) return 'disk'
  if (type.includes('network_interface') || type.includes('_nic')) return 'NIC'
  if (type.includes('public_ip')) return 'public IP'
  if (type.includes('network') || type.includes('subnet') || type.includes('vnet')) return 'network'
  if (type.includes('resource_group')) return 'resource group'
  return type.replace(/^[a-z]+_/, '').replace(/_/g, ' ')
}

export const aggStatus = (rs) => rs.some((r) => r.status === 'error') ? 'error'
  : rs.every((r) => r.status === 'complete') ? 'complete'
    : rs.some((r) => r.status === 'in-progress') ? 'in-progress' : 'planned'

// --------------------------------------------------------------- terraform
// A resource belongs to a machine when its address carries an INDEX: an address is
// <type>.<role>[_<group>][N]. ONE definition, read by both machinesOf and sharedOf
// below, because they partition the same set and must agree on the cut. They were
// once computed together in the view and a refactor moved only the machine half
// here -- the other half kept rendering from a variable that no longer existed,
// and every Terraform step with resources threw "loose is not defined".
const MACHINE_ADDR = /\.[a-z0-9]+(?:_([a-z0-9_-]+))?\[(\d+)\]\s*$/i

// Group a Terraform model's resources into machines. Key by the optional GROUP slug
// + index so several VM groups (vm_ubuntu[0] and vm_arch[0]) stay separate machines
// instead of collapsing on the shared index [0]. The rest (base volumes, networks)
// is shared infrastructure and is not a machine -- see sharedOf.
export function machinesOf(model) {
  const machines = {}
  for (const [addr, r] of Object.entries((model && model.resources) || {})) {
    const m = addr.match(MACHINE_ADDR)
    if (!m) continue
    const group = m[1] || '', idx = Number(m[2])
    const k = group ? `${group}#${idx}` : String(idx)
    ;(machines[k] || (machines[k] = { key: k, group, idx, comps: [] }))
      .comps.push({ addr, kind: compKind(addr), ...r })
  }
  return Object.values(machines)
    .sort((a, b) => (a.group || '').localeCompare(b.group || '') || a.idx - b.idx)
    // Prefer the real VM name (the domain resource's `name = "…"`, e.g. prod-web-1)
    // over a generic label; fall back to any named component, then group + index.
    .map((m) => {
      // ONLY THE DOMAIN'S OWN NAME NAMES THE MACHINE. The fallback used to be
      // "any component that has a name", and a cloud-init disk's name is a
      // FILENAME -- so a step that had only the ISO to work with labelled the
      // machine "rocky-lab-1-ci.iso". The fleet dedupes by label, so the same
      // machine appeared twice: once as its ISO (from the destroy, which was
      // all that existed for a group whose VMs never got built) and once as
      // itself (from the apply). Eight machines drew twelve rows.
      const named = (m.comps.find((c) => c.kind === 'machine') || {}).name || ''
      return { ...m, status: aggStatus(m.comps), name: named, named: !!named }
    })
}

// The complement of machinesOf: everything that is NOT part of a machine -- base
// images, networks, storage pools, resource groups. TerraformViz lists these under
// "Shared infrastructure". Sorted by address so the panel does not reshuffle itself
// between polls while a run is in flight.
export function sharedOf(model) {
  return Object.entries((model && model.resources) || {})
    .filter(([addr]) => !MACHINE_ADDR.test(addr))
    .map(([addr, r]) => ({ addr, kind: compKind(addr), ...r }))
    .sort((a, b) => a.addr.localeCompare(b.addr))
}

// A shared resource carries the same GROUP suffix its machines do:
// libvirt_volume.base_ubuntu_lab is the base image that disk_ubuntu_lab[N] and
// vm_ubuntu_lab[N] clone from. Same cut as MACHINE_ADDR, minus the index --
// the leading [a-z0-9]+ excludes "_", so it always stops at the role ("base")
// and the rest is the group ("ubuntu_lab").
//
// WHY THIS EXISTS: a shared resource has no cell of its own on the grid, so a
// run whose ONLY failures were base_ubuntu_lab and base_rocky_lab drew eight
// green rows under a step card that said "Failed". The failure has to reach
// the machines it blocked or the picture contradicts the step.
const SHARED_GROUP = /\.[a-z0-9]+_([a-z0-9_-]+)\s*$/i

export function blockedGroups(model) {
  const out = {}
  for (const r of sharedOf(model)) {
    if (r.status !== 'error') continue
    const m = r.addr.match(SHARED_GROUP)
    if (m) out[m[1]] = r
  }
  return out
}

// The shared resource each group is waiting ON, by group slug -- the base image
// still downloading while its machines sit at "not yet". Reported on those
// machines rather than as a row of its own: a build standing still for ten
// minutes should say WHY on the machine that is standing still.
export function waitingOnShared(model) {
  const out = {}
  for (const r of sharedOf(model)) {
    if (r.status !== 'in-progress') continue
    const m = r.addr.match(SHARED_GROUP)
    if (m) out[m[1]] = r
  }
  return out
}

// Terraform's own sub-steps. A VM is not one action: it is a disk, a cloud-init
// image, a NIC and the domain itself, and a build that stalls does it on ONE of
// them. Collapsing all four into a single dot threw that away.
//
// THE ORDER IS THE DEPENDENCY ORDER, and it is not the order you would guess.
// This said "almost always the disk, while the base image copies", which
// confused the SHARED base volume with the per-machine disk. In the HCL this
// generates (backend/infra.py):
//
//   libvirt_cloudinit_disk.ci   pool + a file -- NO volume dependency at all
//   libvirt_volume.disk         base_volume_id -> waits for the shared base
//   libvirt_domain.vm           references both -> waits for the two above
//
// So cloud-init is the one with nothing to wait for and it finishes FIRST; the
// per-machine disk is a fast copy-on-write clone that cannot start until the
// shared base image has downloaded, which is the slow part and has its own row
// under SHARED INFRASTRUCTURE. Drawing disk first made the live run look broken:
// the middle dot lit while the one to its left still said "planned", in a row
// that reads left to right as a sequence. Reported twice before this was read
// properly.
//
// Reported as "the whole pipeline should be displayed from start to finish",
// clarified as "not just the playbooks, terraform, controller enrollment
// inventory enrollment etc": Ansible had a column per task and every other step
// had one dot for everything it did.
export const TF_COMP_ORDER = { 'cloud-init': 0, disk: 1, NIC: 2, machine: 3 }

export function terraformComps(model) {
  // The component kinds THIS run has, in build order. Derived from the run
  // rather than hardcoded: a provider with no separate NIC resource, or an extra
  // kind, must not produce an empty column or lose one.
  const kinds = new Set()
  for (const m of machinesOf(model)) for (const c of m.comps) kinds.add(c.kind)
  return [...kinds].sort((a, b) =>
    (TF_COMP_ORDER[a] ?? 9) - (TF_COMP_ORDER[b] ?? 9) || a.localeCompare(b))
}

// A machine's IDENTITY, stable across steps and independent of what any one
// step happened to know its name. Rows are reconciled on this; labels are only
// what gets drawn.
export const machineKey = (m) => `m:${m.group}#${m.idx}`

// Everything the graphic draws a row for, in order, each with its identity.
//
// RECONCILED BY IDENTITY, NOT BY LABEL. A machine whose domain resource is in
// one step's plan but not another's is still one machine; keying on the string
// a step could produce split it in two. The best label seen in any step wins,
// so the row carries the real VM name even when the step being looked at never
// learned it -- which also matters because the Ansible columns match hosts by
// that name.
export function rowsFrom(stages, extra = []) {
  const list = stages || []
  // PASS ONE: the label each Terraform machine ENDS UP with, worked out before
  // anything is placed. It has to be known up front because a host that Ansible
  // names must land ON the machine Terraform built, and that machine's real
  // name may only appear in a later step than the one being read.
  const best = new Map()
  for (const s of list) {
    if (!s || s.engine !== 'terraform') continue
    for (const m of machinesOf(s.model)) {
      const k = machineKey(m), cur = best.get(k)
      if (!cur || (m.named && !cur.named)) {
        best.set(k, { name: machineLabel(m), named: m.named })
      }
    }
  }
  const keyOfLabel = new Map()
  for (const [k, v] of best) keyOfLabel.set(v.name, k)
  // ANSIBLE NAMES A HOST BY ITS HOSTNAME, AND THAT IS THE MACHINE TERRAFORM
  // BUILT -- the same row, not a neighbour. Keying machines by identity and
  // hosts by name put them in separate namespaces that could never meet, so
  // every machine was drawn twice: once from the build, once from the play that
  // configured it. Eight machines, twenty rows.
  const rowKey = (n) => keyOfLabel.get(n) || ('h:' + n)

  const byKey = new Map()
  const push = (key, label, strong) => {
    const cur = byKey.get(key)
    if (!cur) byKey.set(key, { key, name: label, strong })
    else if (strong && !cur.strong) { cur.name = label; cur.strong = true }
  }
  for (const s of list) {
    if (s && s.engine === 'terraform') {
      for (const m of machinesOf(s.model)) {
        push(machineKey(m), (best.get(machineKey(m)) || {}).name || machineLabel(m), true)
      }
      // NO ROWS FOR SHARED INFRASTRUCTURE. A qcow2 is not a machine, and rows
      // in this graphic are machines. Giving base images rows of their own to
      // show their progress was the wrong answer to "this is not being
      // reflected" -- it is reflected on the machines WAITING for it, below,
      // where it means something to the person reading.
    } else {
      for (const n of namesOf(s && s.engine, s && s.model)) if (n) push(rowKey(n), n, true)
    }
  }
  for (const n of extra || []) if (n) push(rowKey(n), n, true)
  return [...byKey.values()].map(({ key, name }) => ({ key, name }))
}

// WHAT A ROW IS CALLED. The domain's own name first; then the hostname read out
// of the cloud-init ISO; then group + index.
//
// The middle one is why this is not a one-liner. A destroy of a group whose VMs
// never got built has only the ISOs to work with -- run #175 died on rocky's
// base image, so rocky's disks and domains were never created -- and the rows
// came out "rocky_lab #1": the internal terraform slug, underscore and all,
// beside six rows of real hostnames.
//
// The hostname is right there in the filename. SLEP generates the ISO as
// "<hostname>-ci.iso" (infra.py), so rocky-lab-1-ci.iso IS rocky-lab-1. That is
// reading a name out of a known format, not the mistake that drew twelve rows
// for eight machines -- THAT was using the filename itself as the label, and the
// guard is the suffix: no -ci.iso, no derivation.
const CI_NAME = /^(.+)-ci\.iso$/i
const fromCloudInit = (m) => {
  const c = (m.comps || []).find((x) => x.kind === 'cloud-init' && CI_NAME.test(x.name || ''))
  return c ? c.name.match(CI_NAME)[1] : ''
}

export const machineLabel = (m) =>
  m.name || fromCloudInit(m)
  || (m.group ? `${m.group.replace(/_/g, '-')} #${m.idx + 1}` : `Machine ${m.idx + 1}`)

// Is this Terraform run tearing down rather than building? Drives the wording so a
// teardown reads destroyed/destroying instead of created/building.
export function isDestroy(model) {
  const acts = Object.values((model && model.resources) || {}).map((r) => r.action)
  const plan = model && model.plan
  return (acts.length > 0 && acts.includes('destroy') && !acts.includes('create') && !acts.includes('update'))
    || (!!plan && plan.add === 0 && plan.change === 0 && plan.destroy > 0)
}

// ------------------------------------------------------------------- fleet
// Every name this step knows about, in the order it knows them.
export function namesOf(engine, model) {
  if (!model) return []
  if (engine === 'terraform') return machinesOf(model).map(machineLabel)
  if (engine === 'enroll') return (model.hosts || []).map((h) => h.name).filter(Boolean)
  if (engine === 'inventory') return []     // its log names no hosts, only a count
  return Object.keys(model.hosts || {})
}

// THE FLEET: every machine the sequence touches, in sequence order.
//
// Union rather than "whatever the selected step knows", because that is the whole
// point -- a machine Terraform created must still be on the graph while Ansible is
// configuring it, and must already be on the graph (waiting) before Ansible has
// reached it. First-seen order wins, so the machines come out in the order
// Terraform built them rather than alphabetically by whichever step ran last.
//
// `stages` is [{engine, model}] in sequence order. `extra` is any names known from
// outside the logs (the inventory seeded into an Ansible step), appended.
export function fleetFrom(stages, extra = []) {
  const seen = new Set(), out = []
  for (const s of stages || []) {
    for (const n of namesOf(s && s.engine, s && s.model)) {
      if (n && !seen.has(n)) { seen.add(n); out.push(n) }
    }
  }
  for (const n of extra || []) if (n && !seen.has(n)) { seen.add(n); out.push(n) }
  return out
}

// ------------------------------------------------------- one node, one step
// What this step says about this machine, in THIS STEP'S OWN WORDS.
//
// Returns {status, word, color, detail, busy}. `status` is the key the legend is
// built from; `word` is what the node says; `detail` is the second line. A machine
// this step has nothing to say about is "waiting", which is a real answer: the
// step has not reached it yet.
export function nodeState(engine, model, name) {
  const waiting = { status: 'waiting', word: 'waiting', color: '#7d8ca3', detail: '', busy: false }
  if (!model) return waiting

  if (engine === 'terraform') {
    const m = machinesOf(model).find((x) => machineLabel(x) === name)
    if (!m) return waiting
    const destroying = isDestroy(model)
    const busy = m.comps.find((c) => c.status === 'in-progress')
    const done = m.comps.filter((c) => c.status === 'complete').length
    const word = m.status === 'complete' ? (destroying ? 'destroyed' : 'created')
      : m.status === 'error' ? 'error'
        : busy ? (destroying ? 'destroying' : 'building') : 'planned'
    const detail = busy
      ? `${busy.kind}${busy.elapsed ? ' · ' + busy.elapsed : ''} (${done}/${m.comps.length})`
      : ''
    return { status: m.status, word, color: TF_COLOR[m.status], detail, busy: m.status === 'in-progress' }
  }

  if (engine === 'enroll') {
    const h = (model.hosts || []).find((x) => x.name === name)
    if (!h) return model.done
      ? { status: 'notrun', word: 'not enrolled', color: HOST_COLOR.notrun, detail: '', busy: false }
      : waiting
    return h.ok
      ? { status: 'ok', word: 'enrolled', color: HOST_COLOR.ok, detail: h.ip || '', busy: false }
      : { status: 'failed', word: 'failed', color: HOST_COLOR.failed, detail: h.detail || '', busy: false }
  }

  if (engine === 'inventory') {
    const raw = String(model.raw || '')
    if (/^\s*!!/m.test(raw)) return { status: 'failed', word: 'error', color: HOST_COLOR.failed, detail: '', busy: false }
    if (/Built inventory/.test(raw)) return { status: 'ok', word: 'in inventory', color: HOST_COLOR.ok, detail: '', busy: false }
    return { status: 'pending', word: 'reading…', color: HOST_COLOR.pending, detail: '', busy: true }
  }

  // Ansible. A host in the inventory that the play has not reached yet is
  // pending -- NOT absent, which is why the graph is seeded from the fleet
  // rather than from this model's own keys.
  const h = (model.hosts || {})[name]
  if (!h) return { status: 'pending', word: 'pending', color: HOST_COLOR.pending, detail: '', busy: false }
  const status = h.last || 'pending'
  const parts = []
  for (const k of ['ok', 'changed', 'failed', 'unreachable', 'skipped']) {
    if (h[k]) parts.push(`${h[k]} ${k}`)
  }
  return {
    status, word: status, color: HOST_COLOR[status] || HOST_COLOR.pending,
    detail: parts.join(' · '),
    busy: status !== 'failed' && status !== 'unreachable' && !model.recap,
  }
}

// ------------------------------------------------------------------ legend
// The words THIS step uses, which is what the operator asked for: Terraform goes
// on saying created/building/planned/error and Ansible goes on saying
// ok/changed/failed/unreachable, rather than one neutral vocabulary that means
// slightly the wrong thing in both.
export function legendFor(engine, model) {
  if (engine === 'terraform') {
    const d = isDestroy(model)
    return [
      { key: 'complete', label: d ? 'destroyed' : 'created', color: TF_COLOR.complete },
      { key: 'in-progress', label: d ? 'destroying' : 'building', color: TF_COLOR['in-progress'] },
      { key: 'planned', label: 'planned', color: TF_COLOR.planned },
      { key: 'error', label: 'error', color: TF_COLOR.error },
      // Drawn hollow: a machine with no component of that kind at all.
      { key: 'absent', label: 'not part of this machine', color: HOST_COLOR.absent },
    ]
  }
  if (engine === 'enroll') {
    return [
      { key: 'ok', label: 'enrolled', color: HOST_COLOR.ok },
      { key: 'failed', label: 'failed', color: HOST_COLOR.failed },
      { key: 'waiting', label: 'waiting', color: HOST_COLOR.pending },
    ]
  }
  if (engine === 'inventory') {
    return [
      { key: 'ok', label: 'in inventory', color: HOST_COLOR.ok },
      { key: 'failed', label: 'error', color: HOST_COLOR.failed },
      { key: 'pending', label: 'reading', color: HOST_COLOR.pending },
    ]
  }
  return [
    { key: 'ok', label: 'ok', color: HOST_COLOR.ok },
    { key: 'changed', label: 'changed', color: HOST_COLOR.changed },
    { key: 'failed', label: 'failed', color: HOST_COLOR.failed },
    { key: 'unreachable', label: 'unreachable', color: HOST_COLOR.unreachable },
    { key: 'skipped', label: 'skipped', color: HOST_COLOR.skipped },
    { key: 'pending', label: 'pending', color: HOST_COLOR.pending },
  ]
}

// Everything the graph needs for one step: the nodes (whole fleet, this step's
// words) and the legend to read them by.
export function fleetView(stages, selectedEngine, selectedModel, extra = []) {
  const fleet = fleetFrom(stages, extra)
  return {
    fleet,
    nodes: fleet.map((name) => ({ name, ...nodeState(selectedEngine, selectedModel, name) })),
    legend: legendFor(selectedEngine, selectedModel),
  }
}



export const STEP_LABEL = {
  terraform: 'Terraform', inventory: 'Inventory', ansible: 'Ansible', enroll: 'Enroll',
}
export const stepLabel = (engine) => STEP_LABEL[engine] || (engine || 'step')

// A host's effective status per task: once it fails or goes unreachable (or the
// play has ended) the tasks it never reached are "didn't run", not "pending".
// Same rule the task matrix has always drawn -- a host that died at task 2 must
// not show 30 hopeful grey dots after it.
export function effectiveTasks(model, name, done) {
  const n = Math.max(0, (model && model.tasks) || 0)
  const seen = ((model && model.hostTasks) || {})[name] || []
  const out = []
  let stopped = false
  for (let i = 0; i < n; i++) {
    const st = seen[i]
    if (st) {
      if (st === 'failed' || st === 'unreachable') stopped = true
      out.push(st)
    } else {
      out.push((stopped || done) ? 'notrun' : 'pending')
    }
  }
  return out
}

// A step that has stopped, whatever the outcome. Used to tell "this machine has
// not been reached yet" from "this step is over and did not touch it".
export const ENDED_STEP = new Set(['success', 'failed', 'canceled', 'cancelled', 'error'])

export function runGrid(stages, extra = []) {
  const list = stages || []
  const fleetRows = rowsFrom(list, extra)
  const fleet = fleetRows.map((r) => r.name)
  const cols = []
  list.forEach((s, si) => {
    const tasks = (s && s.engine === 'ansible' && s.model && s.model.tasks) || 0
    const comps = (s && s.engine === 'terraform' && s.model) ? terraformComps(s.model) : []
    if (comps.length) {
      for (const k of comps) {
        cols.push({
          kind: 'tfcomp', stageIndex: si, engine: 'terraform',
          group: stepLabel('terraform'), label: k, comp: k,
        })
      }
    } else if (tasks > 0) {
      for (let i = 0; i < tasks; i++) {
        cols.push({
          kind: 'task', stageIndex: si, engine: 'ansible', group: stepLabel('ansible'),
          label: (s.model.taskList && s.model.taskList[i] && s.model.taskList[i].name)
            || ('task ' + (i + 1)),
          task: i,
        })
      }
    } else {
      // A step with nothing parsed yet is still a column -- the run HAS that
      // step, and leaving it out until it reports would make the graphic change
      // width as the pipeline advances.
      cols.push({
        kind: 'stage', stageIndex: si, engine: s && s.engine,
        group: stepLabel(s && s.engine), label: stepLabel(s && s.engine),
      })
    }
  })
  const rows = fleetRows.map(({ name, key }) => ({
    name,
    key,
    cells: cols.map((c) => {
      const s = list[c.stageIndex] || {}
      if (c.kind === 'tfcomp') {
        const m = machinesOf(s.model).find((x) => machineKey(x) === key)
        const comp = m && m.comps.find((x) => x.kind === c.comp)
        if (!comp) {
          // This machine has no component of this kind. Saying "not yet" would be
          // a lie about something that is never coming.
          return { status: 'absent', word: 'none', color: HOST_COLOR.absent,
                   detail: `this machine has no ${c.comp}`,
                   step: c.group, label: c.label }
        }
        const d = isDestroy(s.model)
        const pending = comp.status === 'planned' || comp.status === 'in-progress'
        // A shared resource this machine's group needed (its base image) failed,
        // so this component never got its turn. It is not "planned" -- nothing
        // more is coming for it.
        const blocker = (pending && m) ? blockedGroups(s.model)[m.group] : null
        // SAY WHAT IT IS WAITING FOR. Not a row of its own -- the reason sits
        // on the machine that is held up by it.
        const waitingFor = (pending && m && !blocker)
          ? waitingOnShared(s.model)[m.group] : null
        // The step is over. Anything still planned or building never ran and
        // never will: the same lie effectiveTasks() already stopped telling
        // about Ansible tasks, told here about Terraform resources.
        const over = ENDED_STEP.has(s.status)
        const status = blocker ? 'error'
          : (over && pending) ? 'notrun' : comp.status
        const word = status === 'complete' ? (d ? 'destroyed' : 'created')
          : status === 'in-progress' ? (d ? 'destroying' : 'building')
            : status === 'error' ? (blocker ? 'blocked' : 'error')
              : status === 'notrun' ? 'didn\u2019t run' : 'planned'
        return {
          status, word,
          color: status === 'notrun' ? HOST_COLOR.notrun
            : (TF_COLOR[status] || HOST_COLOR.pending),
          detail: blocker
            ? `${blocker.addr} failed: ${blocker.error || 'see the step output'}`
            : waitingFor
              ? `waiting for ${waitingFor.name || waitingFor.addr}`
                + (waitingFor.elapsed ? ` (${waitingFor.elapsed})` : '')
            : comp.error ? comp.error
              : comp.took ? `in ${comp.took}` : (comp.elapsed || ''),
          step: c.group, label: c.label,
          // WHAT IS HAPPENING RIGHT NOW. nodeState() has reported this for a
          // whole step since it was written; the per-column cells never did, so
          // the graphic drew a run in progress and a run that finished having
          // changed something in the same amber dot -- the legend said
          // "changed / in progress" out loud and nobody could tell which.
          busy: status === 'in-progress',
        }
      }
      if (c.kind === 'task') {
        const done = !!(s.model && s.model.recap)
        const eff = effectiveTasks(s.model, name, done)
        const st = eff[c.task] || 'pending'
        // The task running NOW is the first still-pending one after a task that
        // has reported. Task 0 is deliberately left unmarked: "about to start"
        // and "this host has not been reached" look identical there, and the
        // graphic must not claim the first.
        const busy = !done && st === 'pending' && c.task > 0
          && eff[c.task - 1] !== 'pending' && eff[c.task - 1] !== 'notrun'
        return {
          status: st, word: st === 'notrun' ? 'didn’t run' : st,
          color: HOST_COLOR[st] || HOST_COLOR.pending, step: c.group, label: c.label,
          busy,
        }
      }
      const ns = nodeState(c.engine, s.model, name)
      // "WAITING" ON A STEP THAT HAS FINISHED IS THE WRONG WORD.
      //
      // nodeState falls back to waiting whenever a step's log does not mention
      // this machine, which is right while the step is running and wrong the
      // moment it ends. A `terraform apply` that changed nothing -- "Applied +0
      // ~0 -0", the VMs already matched the declaration -- names no resources at
      // all, so every machine came out grey and the legend called that "not
      // yet", for a step whose own tile said Success. Reported as "the terraform
      // and other grey dots need some kind of label... I don't know what that
      // grey means".
      //
      // It means the step finished without touching this machine, which is a
      // normal, healthy outcome and a different fact from "not started". It gets
      // its own state and its own word.
      if (ns.status === 'waiting' && ENDED_STEP.has(s.status)) {
        return {
          status: 'nochange', word: 'no change', color: HOST_COLOR.nochange,
          detail: 'this step finished without changing this machine',
          step: c.group, label: c.label,
        }
      }
      return {
        status: ns.status, word: ns.word, color: ns.color, detail: ns.detail,
        step: c.group, label: c.label,
      }
    }),
  }))
  return { fleet, cols, rows }
}
