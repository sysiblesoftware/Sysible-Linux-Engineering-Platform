import React, { useEffect, useState, useCallback, useRef } from 'react'
import Editor from '@monaco-editor/react'
import { api, getTheme } from '../api.js'
import { defaultInventoryId } from '../inventory.js'
import { Field, Modal, useErr, CopyButton, SecretInput } from '../ui.jsx'
import { SNIPPET_GROUPS as ANSIBLE_SNIPPETS, PLAY_GROUPS } from '../ansibleSnippets.js'
import CollectionsInstall from '../components/CollectionsInstall.jsx'
import { SNIPPET_GROUPS as TERRAFORM_SNIPPETS } from '../terraformSnippets.js'
import { SNIPPET_GROUPS as ANSIBLECFG_SNIPPETS } from '../ansibleCfgSnippets.js'
import { CreateWizard } from './Infrastructure.jsx'

// Mirror of backend/_ansible_group: INI group names allow only letters, digits
// and underscores, and can't start with a digit. Keep in sync so the play-target
// dropdown shows the same group the generated inventory will actually contain.
const ansibleGroup = (name) => {
  let g = (name || '').trim().replace(/[^A-Za-z0-9_]/g, '_')
  if (g && g[0] >= '0' && g[0] <= '9') g = 'g_' + g
  return g || 'ungrouped'
}

// Ansible facts + magic variables offered as editor autocomplete. `d` documents
// the value; entries with dot paths (ansible_default_ipv4.address) insert the
// whole path. Kept practical, not exhaustive — the ones people reach for.
const ANSIBLE_VARS = [
  // Preferred modern form: ansible_facts['name'] (top-level ansible_* fact vars
  // are deprecated). `true` = preferred → sorted first in the completion list.
  ["ansible_facts['hostname']", 'short hostname (preferred over ansible_hostname)', true],
  ["ansible_facts['fqdn']", 'fully-qualified domain name', true],
  ["ansible_facts['default_ipv4']['address']", 'primary IPv4 address', true],
  ["ansible_facts['default_ipv4']['gateway']", 'default gateway', true],
  ["ansible_facts['distribution']", 'e.g. Ubuntu, Rocky, Debian, Archlinux', true],
  ["ansible_facts['distribution_version']", 'e.g. 22.04', true],
  ["ansible_facts['distribution_major_version']", 'e.g. 22', true],
  ["ansible_facts['os_family']", 'e.g. Debian, RedHat, Suse, Archlinux', true],
  ["ansible_facts['architecture']", 'e.g. x86_64, aarch64', true],
  ["ansible_facts['kernel']", 'running kernel version', true],
  ["ansible_facts['processor_vcpus']", 'number of vCPUs', true],
  ["ansible_facts['memtotal_mb']", 'total RAM in MB', true],
  ["ansible_facts['pkg_mgr']", 'package manager, e.g. apt, dnf', true],
  ["ansible_facts['service_mgr']", 'init system, e.g. systemd', true],
  ["ansible_facts['python_version']", 'Python version on the target', true],
  ["ansible_facts['date_time']['iso8601']", 'current time, ISO-8601', true],
  ["ansible_facts['all_ipv4_addresses']", 'list of all IPv4 addresses', true],
  // Legacy top-level fact vars (still work; kept for familiarity).
  ['ansible_hostname', 'short hostname of the target'],
  ['ansible_fqdn', 'fully-qualified domain name'],
  ['ansible_nodename', 'hostname as the OS reports it (uname -n)'],
  ['ansible_domain', 'DNS domain of the host'],
  ['ansible_distribution', 'e.g. Ubuntu, Rocky, Debian, Archlinux'],
  ['ansible_distribution_version', 'e.g. 22.04'],
  ['ansible_distribution_major_version', 'e.g. 22'],
  ['ansible_distribution_release', 'e.g. jammy'],
  ['ansible_os_family', 'e.g. Debian, RedHat, Suse, Archlinux'],
  ['ansible_system', 'e.g. Linux'],
  ['ansible_kernel', 'running kernel version'],
  ['ansible_architecture', 'e.g. x86_64, aarch64'],
  ['ansible_machine', 'hardware machine type'],
  ['ansible_processor_vcpus', 'number of vCPUs'],
  ['ansible_processor_cores', 'CPU cores per socket'],
  ['ansible_memtotal_mb', 'total RAM in MB'],
  ['ansible_memfree_mb', 'free RAM in MB'],
  ['ansible_default_ipv4.address', 'primary IPv4 address'],
  ['ansible_default_ipv4.gateway', 'default gateway'],
  ['ansible_default_ipv4.interface', 'primary interface name'],
  ['ansible_all_ipv4_addresses', 'list of all IPv4 addresses'],
  ['ansible_interfaces', 'list of network interface names'],
  ['ansible_default_ipv6.address', 'primary IPv6 address'],
  ['ansible_dns.nameservers', 'configured DNS servers'],
  ['ansible_env', 'dict of the remote user’s environment'],
  ['ansible_user_id', 'remote user name'],
  ['ansible_user_dir', 'remote user home directory'],
  ['ansible_python_version', 'Python version on the target'],
  ['ansible_python.executable', 'Python interpreter path'],
  ['ansible_date_time.iso8601', 'current time, ISO-8601'],
  ['ansible_date_time.date', 'current date (YYYY-MM-DD)'],
  ['ansible_date_time.epoch', 'current time, epoch seconds'],
  ['ansible_uptime_seconds', 'seconds since boot'],
  ['ansible_mounts', 'list of mounted filesystems'],
  ['ansible_devices', 'dict of block devices'],
  ['ansible_selinux.status', 'SELinux status'],
  ['ansible_service_mgr', 'init system, e.g. systemd'],
  ['ansible_pkg_mgr', 'package manager, e.g. apt, dnf'],
  ['ansible_virtualization_type', 'e.g. kvm, docker, VMware'],
  ['ansible_facts', 'the full facts dict (ansible_facts.hostname, …)'],
  // magic / connection variables
  ['inventory_hostname', 'name of the current host in the inventory'],
  ['inventory_hostname_short', 'inventory hostname up to the first dot'],
  ['group_names', 'list of groups the current host is in'],
  ['groups', 'dict of all groups → their hosts'],
  ['hostvars', 'dict of every host’s variables (hostvars[name])'],
  ['ansible_play_hosts', 'hosts remaining in the current play'],
  ['ansible_host', 'address Ansible connects to'],
  ['ansible_port', 'SSH port'],
  ['ansible_user', 'SSH user'],
  ['ansible_become_user', 'user to become (sudo)'],
  ['inventory_dir', 'directory of the inventory source'],
  ['playbook_dir', 'directory of the running playbook'],
  ['role_name', 'name of the current role'],
  ['role_path', 'path of the current role'],
  ['ansible_version.full', 'Ansible version string'],
  ['item', 'the current item in a loop'],
  ['ansible_loop.index', '1-based loop index'],
  ['omit', 'placeholder to skip a parameter'],
]

// Register Ansible-variable autocomplete once per Monaco instance. Suggestions
// appear inside a {{ … }} expression, or when the token being typed looks like an
// Ansible variable (ansible_*, inventory_*, groups, hostvars, item, …).
let _ansibleSetup = false
function registerAnsible(monaco) {
  if (_ansibleSetup) return
  _ansibleSetup = true
  monaco.languages.registerCompletionItemProvider('yaml', {
    triggerCharacters: ['_', '.', '{', ' '],
    provideCompletionItems(model, position) {
      const line = model.getValueInRange({ startLineNumber: position.lineNumber, startColumn: 1, endLineNumber: position.lineNumber, endColumn: position.column })
      const token = (line.match(/[\w.]*$/) || [''])[0]
      const inJinja = line.lastIndexOf('{{') > line.lastIndexOf('}}')
      if (!inJinja && !/^(ansible|inventory|group|host|item|play|role|omit)/i.test(token)) return { suggestions: [] }
      // Replace the whole dotted token so "ansible_default_ipv4." completes cleanly.
      const range = { startLineNumber: position.lineNumber, endLineNumber: position.lineNumber, startColumn: position.column - token.length, endColumn: position.column }
      return {
        suggestions: ANSIBLE_VARS.map(([label, doc, pref]) => ({
          label, kind: monaco.languages.CompletionItemKind.Variable,
          insertText: label, detail: pref ? 'Ansible fact (preferred)' : 'Ansible variable',
          documentation: doc, range, sortText: (pref ? '0' : '1') + label,
        })),
      }
    },
  })
}

// A lightweight YAML syntax checker — no full parser (airgap-friendly), just the
// gotchas that actually bite: tab indentation, and unbalanced Jinja/flow brackets.
// Returns markers {line, col, endCol, message, severity}.
function lintYaml(text) {
  const out = []
  const M = (line, col, endCol, message, severity) => out.push({ line, col, endCol, message, severity })
  text.split('\n').forEach((raw, i) => {
    const line = i + 1
    const indent = (raw.match(/^[ \t]*/) || [''])[0]
    const tab = indent.indexOf('\t')
    if (tab >= 0) M(line, tab + 1, indent.length + 1, 'YAML forbids tabs for indentation — use spaces.', 'error')
    const s = raw.replace(/#.*/, '')                       // drop trailing comment (naive)
    const count = (str, re) => (str.match(re) || []).length
    if (count(s, /\{\{/g) !== count(s, /\}\}/g)) M(line, 1, raw.length + 1, "Unbalanced '{{ … }}' on this line.", 'warning')
    if (count(s, /\{%/g) !== count(s, /%\}/g)) M(line, 1, raw.length + 1, "Unbalanced '{% … %}' on this line.", 'warning')
    // Flow collections: strip Jinja + quoted strings, then balance [] and {}.
    const c = s.replace(/\{\{[\s\S]*?\}\}|\{%[\s\S]*?%\}|\{#[\s\S]*?#\}/g, '')
      .replace(/"(?:\\.|[^"\\])*"|'[^']*'/g, '')
    if (count(c, /\[/g) !== count(c, /\]/g)) M(line, 1, raw.length + 1, "Unbalanced '[ ]' on this line.", 'warning')
    if (count(c, /\{/g) !== count(c, /\}/g)) M(line, 1, raw.length + 1, "Unbalanced '{ }' on this line.", 'warning')
    // Exact apt/deb version pin (e.g. nginx=1.24.0-2ubuntu7.11). Ubuntu keeps only the
    // current build in its pool, so a pinned one 404s once a security update replaces it
    // (a common, confusing 'Failed to fetch … 404' at apt time). Require a Debian-style
    // revision (…-N / …~ / …+) after '=' so plain key=value / '==' comparisons don't trip it.
    const pin = /(^|[\s,\[-])([A-Za-z][A-Za-z0-9.+-]*)=([0-9][A-Za-z0-9.+~:]*[-~+][A-Za-z0-9.+~:]*)/.exec(s)
    if (pin) {
      const col = pin.index + pin[0].indexOf(pin[2]) + 1
      M(line, col, col + pin[2].length + 1 + pin[3].length,
        `Exact version pin "${pin[2]}=${pin[3]}" — Ubuntu drops superseded builds from the pool, so this 404s after a security update. Install "${pin[2]}" unpinned for the current version (or expect to bump this pin).`,
        'warning')
    }
  })
  return out
}

const langFor = (path) => {
  if (path.endsWith('ansible.cfg') || path.endsWith('.ini') || path.endsWith('.cfg')) return 'ini'
  if (path.endsWith('.tf') || path.endsWith('.hcl')) return 'hcl'
  if (path.endsWith('.yml') || path.endsWith('.yaml') || path.endsWith('.sls')) return 'yaml'
  if (path.endsWith('.json')) return 'json'
  if (path.endsWith('.sh')) return 'shell'
  if (path.endsWith('.py')) return 'python'
  return 'plaintext'
}

// Pick the snippet library + wording for the open file's engine, so "+ Task"
// becomes "+ Resource" on Terraform files.
const snippetsFor = (path) => {
  const p = (path || '').toLowerCase()
  // ansible.cfg gets a settings palette (sections + options at their defaults) so
  // the config can be assembled from the menu rather than remembered/hand-typed.
  if (p === 'ansible.cfg' || p.endsWith('/ansible.cfg')) return { groups: ANSIBLECFG_SNIPPETS, verb: 'Setting', engine: 'ansiblecfg' }
  if (p.endsWith('.tf') || p.endsWith('.hcl')) return { groups: TERRAFORM_SNIPPETS, verb: 'Resource', engine: 'terraform' }
  // Ansible palette leads with playbook-structure blocks, then the task library.
  return { groups: [...PLAY_GROUPS, ...ANSIBLE_SNIPPETS], verb: 'Task', engine: 'ansible' }
}

export default function Ide({ project, onBack, onRun, onInfraChanged, theme }) {
  const [tree, setTree] = useState([])
  const [path, setPath] = useState(null)
  const [content, setContent] = useState('')
  const [saved, setSaved] = useState(true)
  const [autosave, setAutosave] = useState(() => { try { return localStorage.getItem('slep.autosave') === '1' } catch { return false } })
  const [runOpen, setRunOpen] = useState(false)
  const [pipeOpen, setPipeOpen] = useState(false)
  const [newOpen, setNewOpen] = useState(false)
  const [infraWizOpen, setInfraWizOpen] = useState(false)   // Build-infrastructure wizard for THIS project
  const [isInfra, setIsInfra] = useState(false)             // already an infra project? (hides "Build Infrastructure")
  useEffect(() => { api('infra').then((d) => setIsInfra((d.infra || []).some((x) => x.project_id === project.id))).catch(() => {}) }, [project.id])
  const [taskOpen, setTaskOpen] = useState(false)
  const [playOpen, setPlayOpen] = useState(false)
  const [collOpen, setCollOpen] = useState(false)
  const [targets, setTargets] = useState(['all', 'localhost'])   // host patterns for `hosts:`
  const [delPath, setDelPath] = useState(null)
  const [renPath, setRenPath] = useState(null)
  const [gitOpen, setGitOpen] = useState(false)
  const [menu, setMenu] = useState(null)   // {x, y} custom editor context menu
  const [treeW, setTreeW] = useState(() => { try { return Number(localStorage.getItem('slep.treeW')) || 224 } catch { return 224 } })
  const editorRef = useRef(null)
  const snip = snippetsFor(path)

  // Gather `hosts:` targets from the operator's inventories — the group names
  // (Controller environments) their hosts carry — so play targeting can be picked,
  // not memorized. Groups are stored COMMA-separated, and a single group may
  // contain spaces ("Sysible Labs"); we split on commas only and sanitize each to
  // the exact group Ansible will see at run time (spaces → underscores), so the
  // dropdown offers "Sysible_Labs" (one entry), not "Sysible" + "Labs".
  useEffect(() => {
    let live = true
    ;(async () => {
      try {
        const d = await api('inventories')
        const groups = new Set()
        for (const inv of d.inventories || []) {
          try {
            const h = await api(`inventories/${inv.id}/hosts`)
            for (const host of h.hosts || []) (host.groups || '').split(',').forEach((g) => {
              const s = ansibleGroup(g); if (g.trim()) groups.add(s)
            })
          } catch { /* skip an unreadable inventory */ }
        }
        if (live) setTargets(['all', 'localhost', ...[...groups].sort()])
      } catch { /* no inventories yet — defaults stand */ }
    })()
    return () => { live = false }
  }, [project.id])

  // A brand-matched Monaco theme (defined once, before the editor mounts) so the
  // editor surface uses the SLEP palette instead of stock vs-dark.
  const defineTheme = (monaco) => {
    monaco.editor.defineTheme('sysible-dark', {
      base: 'vs-dark', inherit: true, rules: [],
      colors: {
        'editor.background': '#0d1117',
        'editor.foreground': '#e9f0f7',
        'editorLineNumber.foreground': '#4a5a72',
        'editorLineNumber.activeForeground': '#9aa7bd',
        'editorCursor.foreground': '#63c869',
        'editor.selectionBackground': '#2a3b55',
        'editor.lineHighlightBackground': '#12161f',
        'editorIndentGuide.background': '#1c2432',
        'editorIndentGuide.activeBackground': '#33405a',
        'editorGutter.background': '#0d1117',
        'editorWidget.background': '#12161f',
        'editorWidget.border': '#232b3a',
      },
    })
    monaco.editor.defineTheme('sysible-light', {
      base: 'vs', inherit: true, rules: [],
      colors: {
        'editor.background': '#ffffff',
        'editor.foreground': '#131a26',
        'editorLineNumber.foreground': '#9aa7bd',
        'editorLineNumber.activeForeground': '#556072',
        'editorCursor.foreground': '#2e7d32',
        'editor.selectionBackground': '#cfe3d3',
        'editor.lineHighlightBackground': '#f1f4f9',
        'editorIndentGuide.background': '#e5e9f0',
        'editorGutter.background': '#ffffff',
      },
    })
  }
  const monacoRef = useRef(null)

  // Before mount: brand theme + Ansible-variable autocomplete.
  const beforeMount = (monaco) => { defineTheme(monaco); registerAnsible(monaco) }

  // Lightweight YAML syntax check → editor squiggles/markers. YAML files only.
  const validate = () => {
    const ed = editorRef.current, monaco = monacoRef.current
    if (!ed || !monaco) return
    const model = ed.getModel(); if (!model) return
    if (langFor(path || '') !== 'yaml') { monaco.editor.setModelMarkers(model, 'slep-yaml', []); return }
    const markers = lintYaml(model.getValue()).map((m) => ({
      startLineNumber: m.line, startColumn: m.col, endLineNumber: m.line, endColumn: m.endCol,
      message: m.message, severity: m.severity === 'error' ? monaco.MarkerSeverity.Error : monaco.MarkerSeverity.Warning,
    }))
    monaco.editor.setModelMarkers(model, 'slep-yaml', markers)
  }

  // Read the current selection (or the whole current line when nothing is
  // selected — matching editor norms for copy/cut).
  const selectionText = (ed) => {
    const model = ed.getModel(); const sel = ed.getSelection()
    if (!sel || sel.isEmpty()) { const ln = sel ? sel.startLineNumber : 1; return model.getLineContent(ln) + '\n' }
    return model.getValueInRange(sel)
  }
  const doCopy = async (ed) => { try { await navigator.clipboard.writeText(selectionText(ed)) } catch { ed.trigger('menu', 'editor.action.clipboardCopyAction') } }
  const doCut = async (ed) => {
    const sel = ed.getSelection()
    try {
      await navigator.clipboard.writeText(selectionText(ed))
      if (sel && !sel.isEmpty()) ed.executeEdits('cut', [{ range: sel, text: '', forceMoveMarkers: true }])
      else ed.trigger('menu', 'editor.action.deleteLines')
      setSaved(false)
    } catch { ed.trigger('menu', 'editor.action.clipboardCutAction') }
    ed.focus()
  }
  const doPaste = async (ed) => {
    try {
      const text = await navigator.clipboard.readText()
      ed.executeEdits('paste', [{ range: ed.getSelection(), text, forceMoveMarkers: true }])
      setSaved(false); ed.focus()
    } catch {
      alert('Your browser blocked clipboard read. Use Ctrl+V (⌘V on Mac) to paste — that always works.')
    }
  }
  // Delete the selection (or the current line when nothing is selected), no clipboard.
  const doDelete = (ed) => {
    const sel = ed.getSelection()
    if (sel && !sel.isEmpty()) ed.executeEdits('delete', [{ range: sel, text: '', forceMoveMarkers: true }])
    else ed.trigger('menu', 'editor.action.deleteLines')
    setSaved(false); ed.focus()
  }
  const menuAction = async (fn) => { const ed = editorRef.current; setMenu(null); if (ed) await fn(ed) }

  const loadTree = useCallback(() => api(`projects/${project.id}/files`).then((d) => setTree(d.files)), [project.id])
  useEffect(() => { loadTree() }, [loadTree])
  // Opened with a target file (e.g. the cadence "Configure"/"Maintain" scaffold)?
  // Open it once on mount so the operator lands directly in that file.
  useEffect(() => { if (project.openFile) open(project.openFile) }, [project.id])

  const open = async (p) => { const d = await api(`projects/${project.id}/file?path=${encodeURIComponent(p)}`); setPath(p); setContent(d.content); setSaved(true) }

  // Ctrl-F across every file in the project. The tree said what existed; nothing
  // said what was IN it, so finding where a variable was set meant opening each
  // file and looking. Explicit (Enter / the button) rather than debounced: this
  // walks the whole project server-side, and firing it per keystroke would mean a
  // full tree scan for every letter of a word.
  const [q, setQ] = useState('')
  const [hits, setHits] = useState(null)        // null = not searching, {} = results
  const [searching, setSearching] = useState(false)
  const [sCase, setSCase] = useState(false)
  const [sRegex, setSRegex] = useState(false)
  const searchRef = useRef(null)
  // Ctrl+Shift+F is the universal "find in files". Bound on the window because the
  // focus is usually inside Monaco, which swallows its own key handling; Monaco
  // itself leaves this chord free (it binds Ctrl+F for find-in-THIS-file).
  useEffect(() => {
    const onKey = (e) => {
      if ((e.ctrlKey || e.metaKey) && e.shiftKey && (e.key === 'F' || e.key === 'f')) {
        e.preventDefault()
        if (searchRef.current) { searchRef.current.focus(); searchRef.current.select() }
      }
    }
    window.addEventListener('keydown', onKey, true)
    return () => window.removeEventListener('keydown', onKey, true)
  }, [])
  const runSearch = async () => {
    if (!q.trim()) { setHits(null); return }
    setSearching(true)
    try {
      const d = await api(`projects/${project.id}/search?q=${encodeURIComponent(q)}`
        + `&case=${sCase ? 'true' : 'false'}&regex=${sRegex ? 'true' : 'false'}`)
      setHits(d)
    } catch (e) { setHits({ error: String(e.message || e), matches: [] }) }
    finally { setSearching(false) }
  }
  // Jumping to a hit: the editor only has the new file's model AFTER content lands,
  // so remember the line and reveal it once that render has happened. When the file
  // is already open there is no re-render to wait for, so reveal straight away.
  const pendingLine = useRef(null)
  const revealLine = (n) => {
    const ed = editorRef.current
    if (!ed || !n) return false
    try { ed.revealLineInCenter(n); ed.setPosition({ lineNumber: n, column: 1 }); ed.focus(); return true }
    catch { return false }
  }
  const openAt = async (p, line) => {
    if (p === path) { revealLine(line); return }
    pendingLine.current = line
    await open(p)
  }
  useEffect(() => {
    if (pendingLine.current == null) return
    const n = pendingLine.current
    // One frame after the model is swapped in, or the reveal lands on the old one.
    const t = setTimeout(() => { if (revealLine(n)) pendingLine.current = null }, 0)
    return () => clearTimeout(t)
  }, [path, content])
  // Open the project's ansible.cfg — the equivalent-of-ansible.cfg configuration
  // file. Seed it from SLEP's starter template on first use, then edit it like any
  // file (it's real ansible.cfg on disk that the runner reads at run time).
  const openConfig = async () => {
    await api(`projects/${project.id}/config/default`, { method: 'POST' })
    await loadTree()
    await open('ansible.cfg')
  }

  // Delete via an in-app dialog (native confirm() can be suppressed by the
  // browser, which silently blocked deletes). try/catch surfaces any error.
  const remove = async (p) => {
    try {
      await api(`projects/${project.id}/file?path=${encodeURIComponent(p)}`, { method: 'DELETE' })
      if (p === path) { setPath(null); setContent('') }
      await loadTree()
    } catch (e) { alert('Could not delete ' + p + ': ' + e.message) }
  }

  // Rename/move a file; keep it open under its new name if it was the open file.
  const rename = async (from, to) => {
    await api(`projects/${project.id}/file/rename`, { method: 'POST', json: { from, to } })
    if (from === path) setPath(to)
    await loadTree()
  }

  // Insert a task snippet at the editor cursor (fires onChange → marks unsaved).
  // Space it out: drop a blank line before the task when it follows other content
  // (so successive inserts read as separate tasks, not one wall of YAML), and end
  // on a fresh line. Idempotent about existing blank lines — never stacks them up.
  const insertTask = (yaml) => {
    const ed = editorRef.current
    if (!ed) return
    const model = ed.getModel()
    const sel = ed.getSelection()
    const pos = sel.getStartPosition()
    const before = model.getValueInRange({ startLineNumber: 1, startColumn: 1, endLineNumber: pos.lineNumber, endColumn: pos.column })
    let text = yaml.replace(/\s+$/, '') + '\n'          // exactly one trailing newline
    if (before.trim() !== '') {                          // there's prior content above
      const trailing = (before.match(/\n*$/) || [''])[0].length
      if (trailing < 2) text = '\n'.repeat(2 - trailing) + text   // ensure a blank line separates
    }
    ed.executeEdits('insert-task', [{ range: sel, text, forceMoveMarkers: true }])
    ed.focus()
    setTaskOpen(false)
  }

  // Build a play header from the dialog's choices.
  const buildPlayHeader = ({ name, hosts, become, gather }) => {
    let h = `- name: ${name || 'Configure hosts'}\n  hosts: ${hosts || 'all'}\n`
    if (become) h += '  become: true\n'
    h += `  gather_facts: ${gather ? 'true' : 'false'}\n  tasks:\n`
    return h
  }

  // Wrap the whole file's bare task list in a play: prepend a header ending in
  // `tasks:`, and re-indent the existing content so its list markers sit at 4
  // spaces (nested under tasks:). This is the fix for "not a valid attribute for
  // a Play" — a task list run as a playbook with no play around it.
  const wrapInPlay = (opts) => {
    const header = buildPlayHeader(opts)
    const lines = (content || '').replace(/\s+$/, '').split('\n')
    const firstDash = lines.find((l) => /^\s*-\s/.test(l))
    const curIndent = firstDash ? (firstDash.match(/^\s*/)[0].length) : 0
    const delta = 4 - curIndent
    const shift = (l) => {
      if (l.trim() === '') return ''
      if (delta > 0) return ' '.repeat(delta) + l
      if (delta < 0) { const lead = l.match(/^\s*/)[0].length; return l.slice(Math.min(-delta, lead)) }
      return l
    }
    const body = lines.map(shift).join('\n')
    setContent(header + body + '\n'); setSaved(false); setPlayOpen(false)
  }

  // Insert just a play header at the cursor (for starting a second play, etc.).
  const insertPlayHeader = (opts) => {
    const ed = editorRef.current
    if (ed) {
      const sel = ed.getSelection()
      ed.executeEdits('insert-play', [{ range: sel, text: buildPlayHeader(opts), forceMoveMarkers: true }])
      ed.focus(); setSaved(false)
    } else { setContent((c) => buildPlayHeader(opts) + (c || '')); setSaved(false) }
    setPlayOpen(false)
  }

  const save = useCallback(async () => {
    if (path == null) return
    await api(`projects/${project.id}/file`, { method: 'PUT', json: { path, content } })
    setSaved(true)
  }, [project.id, path, content])

  useEffect(() => {
    const onKey = (e) => { if ((e.ctrlKey || e.metaKey) && e.key === 's') { e.preventDefault(); save() } }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [save])

  // Autosave: when enabled, persist the open file a short beat after edits stop
  // (each keystroke resets the timer, so it fires once you pause). The preference
  // is remembered across sessions. Manual Save / Ctrl+S still work alongside it.
  const toggleAutosave = (on) => { setAutosave(on); try { localStorage.setItem('slep.autosave', on ? '1' : '0') } catch { /* ignore */ } }
  useEffect(() => {
    if (!autosave || saved || path == null) return
    const t = setTimeout(() => { save() }, 800)
    return () => clearTimeout(t)
  }, [autosave, saved, path, content, save])

  // Re-lint when the open file changes (switching files doesn't fire onChange).
  useEffect(() => { validate() }, [path])

  // Resizable file Explorer: drag the divider to widen it so long paths aren't
  // clipped; the width is remembered across sessions.
  useEffect(() => { try { localStorage.setItem('slep.treeW', String(treeW)) } catch { /* ignore */ } }, [treeW])
  const startTreeDrag = (e) => {
    e.preventDefault()
    const startX = e.clientX, startW = treeW
    const move = (ev) => setTreeW(Math.max(150, Math.min(560, startW + (ev.clientX - startX))))
    const up = () => { window.removeEventListener('mousemove', move); window.removeEventListener('mouseup', up); document.body.style.cursor = '' }
    document.body.style.cursor = 'col-resize'
    window.addEventListener('mousemove', move); window.addEventListener('mouseup', up)
  }

  return (
    <>
      <div className="row" style={{ marginBottom: 10 }}>
        <button className="ghost sm" onClick={onBack}>← Projects</button>
        <h2 style={{ margin: 0 }}>{project.name}</h2><span className="muted">{project.slug}</span>
      </div>
      <div className="ide ide-3col" style={{ gridTemplateColumns: `150px ${treeW}px 6px 1fr` }}>
        <div className="ide-actions">
          <div className="ide-actions-h">Actions</div>
          <button className="ghost sm" onClick={() => setNewOpen(true)}>＋ New file</button>
          {!isInfra && (
            <button className="ghost sm" title="Generate a full, working Terraform project here with the infrastructure wizard"
              onClick={() => setInfraWizOpen(true)}>Build Infrastructure</button>
          )}
          {snip.engine === 'ansible' && (
            <button className="ghost sm" onClick={() => setPlayOpen(true)} disabled={path == null}
              title="Wrap this file in a play, or insert a play header (hosts, become, tasks)">Add Play</button>
          )}
          {snip.engine === 'ansible' && (
            <button className="ghost sm" onClick={() => setCollOpen(true)}
              title="Install the Ansible Galaxy collections the modules need">Collections</button>
          )}
          {snip.engine === 'ansible' && (
            <button className="ghost sm" onClick={openConfig}
              title="Edit this project's ansible.cfg — forks, host key checking, become, SSH, roles/collections paths">Config</button>
          )}
          <button className="ghost sm" onClick={() => setTaskOpen(true)} disabled={path == null}
            title={`Insert a ready-made ${snip.engine} ${snip.verb.toLowerCase()} at the cursor`}>Add {snip.verb}</button>
          <button className="ghost sm" onClick={save} disabled={path == null || (autosave && saved)}
            title={autosave ? 'Autosave is on — edits save automatically' : 'Save (Ctrl+S)'}>
            {saved ? 'Saved' : (autosave ? 'Saving…' : 'Save')}</button>
          <label className="row autosave-toggle" style={{ gap: 5, fontSize: 12, cursor: 'pointer', padding: '0 2px' }}
            title="Automatically save edits a moment after you stop typing">
            <input type="checkbox" checked={autosave} onChange={(e) => toggleAutosave(e.target.checked)} style={{ width: 'auto' }} /> Autosave
          </label>
          <button className="ghost sm" title="Version control — commit, push, pull, branches" onClick={() => setGitOpen(true)}>⋔ Git</button>
          <div className="spacer" />
          <button className="ghost sm" title="Run several steps as one pipeline (build → configure → maintain)" onClick={() => setPipeOpen(true)}>Pipeline</button>
          <button className="primary sm" onClick={() => setRunOpen(true)}>Run</button>
        </div>
        <div className="tree">
          <div className="tree-h"><span>Explorer</span><button className="tree-h-btn" title="New file" onClick={() => setNewOpen(true)}>＋</button></div>
          <div className="tree-search">
            <input ref={searchRef} value={q} placeholder="Search all files…  (Ctrl+Shift+F)"
              onChange={(e) => { setQ(e.target.value); if (!e.target.value.trim()) setHits(null) }}
              onKeyDown={(e) => { if (e.key === 'Enter') runSearch(); if (e.key === 'Escape') { setQ(''); setHits(null) } }} />
            <div className="tree-search-opts">
              <label title="Match upper and lower case exactly">
                <input type="checkbox" checked={sCase} onChange={(e) => setSCase(e.target.checked)} />Aa</label>
              <label title="Treat the search as a regular expression. Off, a dot means a dot.">
                <input type="checkbox" checked={sRegex} onChange={(e) => setSRegex(e.target.checked)} />.*</label>
              <button className="tree-h-btn" title="Search every file in this project"
                      disabled={searching || !q.trim()} onClick={runSearch}>{searching ? '…' : 'Find'}</button>
            </div>
          </div>
          {hits && (
            <div className="tree-hits">
              {hits.error
                ? <div className="muted" style={{ padding: 6, fontSize: 12, color: 'var(--danger)' }}>{hits.error}</div>
                : hits.matches.length === 0
                  ? <div className="muted" style={{ padding: 6, fontSize: 12 }}>No match in {hits.files_searched} file(s).</div>
                  : <>
                      <div className="faint" style={{ padding: '4px 6px', fontSize: 11 }}>
                        {hits.matches.length} match{hits.matches.length === 1 ? '' : 'es'} in{' '}
                        {hits.files_with_matches} file{hits.files_with_matches === 1 ? '' : 's'}
                        {hits.truncated ? ' — first 500 shown, narrow the search' : ''}
                      </div>
                      {hits.matches.map((m, i) => (
                        <div key={i} className={'hit' + (m.path === path ? ' active' : '')}
                             title={`${m.path}:${m.line}`} onClick={() => openAt(m.path, m.line)}>
                          <div className="hit-where"><span className="hit-file">{m.path}</span>:{m.line}</div>
                          <div className="hit-line">
                            {m.clipped && <span className="faint">…</span>}
                            {m.text.slice(0, m.col)}
                            <mark>{m.text.slice(m.col, m.col + m.len)}</mark>
                            {m.text.slice(m.col + m.len)}
                          </div>
                        </div>
                      ))}
                    </>}
            </div>
          )}
          {!hits && tree.length === 0 && <div className="muted" style={{ padding: 6, fontSize: 12 }}>Empty project. Click “＋ New file” to start from a template — Ansible playbook or Terraform.</div>}
          {!hits && tree.map((f) => {
            const depth = f.path.split('/').length - 1
            const base = f.path.split('/').pop()
            return (
              <div key={f.path} className={'f ' + (f.type === 'dir' ? 'dir' : '') + (f.path === path ? ' active' : '')} style={{ paddingLeft: 8 + depth * 13 }}>
                <span className="f-name" title={f.path} onClick={() => f.type === 'file' && open(f.path)}>{f.type === 'dir' ? '📁 ' : '📄 '}{base}</span>
                {f.type === 'file' && <button className="f-del" title={'Rename ' + f.path} onClick={(e) => { e.stopPropagation(); setRenPath(f.path) }}>✎</button>}
                <button className="f-del" title={'Delete ' + f.path} onClick={(e) => { e.stopPropagation(); setDelPath(f.path) }}>✕</button>
              </div>
            )
          })}
        </div>
        <div className="ide-gutter" onMouseDown={startTreeDrag} title="Drag to resize the Explorer" />
        <div className="edwrap" onContextMenu={(e) => { if (path != null) { e.preventDefault(); setMenu({ x: e.clientX, y: e.clientY }) } }}>
          <div className="edtool"><span className="muted">{path || 'No file open'}{!saved && ' •'}</span></div>
          <Editor height="100%" theme={(theme || getTheme()) === 'light' ? 'sysible-light' : 'sysible-dark'} path={path || 'untitled'} language={langFor(path || '')}
            value={content} onChange={(v) => { setContent(v ?? ''); setSaved(false); validate() }}
            beforeMount={beforeMount}
            onMount={(ed, monaco) => { editorRef.current = ed; monacoRef.current = monaco; validate() }}
            options={{ minimap: { enabled: false }, fontSize: 13, automaticLayout: true, contextmenu: false }} />
        </div>
      </div>
      {newOpen && <NewFile project={project} onClose={() => setNewOpen(false)} onCreated={(p) => { setNewOpen(false); loadTree(); open(p) }} />}
      {infraWizOpen && <CreateWizard project={project} onClose={() => setInfraWizOpen(false)}
        onDone={() => { setInfraWizOpen(false); setIsInfra(true); loadTree(); open('main.tf'); onInfraChanged && onInfraChanged() }} />}
      {taskOpen && <TaskPalette groups={snip.groups} verb={snip.verb} onClose={() => setTaskOpen(false)} onInsert={insertTask} />}
      {playOpen && <PlayModal targets={targets} hasContent={(content || '').trim().length > 0}
        onClose={() => setPlayOpen(false)} onWrap={wrapInPlay} onInsert={insertPlayHeader} />}
      {collOpen && <CollectionsInstall onClose={() => setCollOpen(false)} />}
      {delPath && (
        <Modal title="Delete file" onClose={() => setDelPath(null)}>
          <div>Delete <b>{delPath}</b>? This can’t be undone.</div>
          <div className="row" style={{ marginTop: 6 }}>
            <div className="spacer" />
            <button className="ghost" onClick={() => setDelPath(null)}>Cancel</button>
            <button className="danger" onClick={() => { const p = delPath; setDelPath(null); remove(p) }}>Delete</button>
          </div>
        </Modal>
      )}
      {renPath && <RenameFile from={renPath} onClose={() => setRenPath(null)}
        onRename={async (to) => { await rename(renPath, to); setRenPath(null) }} />}
      {gitOpen && <GitPanel project={project} onClose={() => setGitOpen(false)} onChanged={() => loadTree()} />}
      {runOpen && <RunModal project={project} currentFile={path} onClose={() => setRunOpen(false)} onLaunched={onRun} />}
      {pipeOpen && <PipelineModal project={project} currentFile={path} onClose={() => setPipeOpen(false)} onLaunched={onRun} />}
      {menu && <EditorMenu at={menu} onClose={() => setMenu(null)}
        items={[
          { label: 'Cut', accel: 'Ctrl+X', run: () => menuAction(doCut) },
          { label: 'Copy', accel: 'Ctrl+C', run: () => menuAction(doCopy) },
          { label: 'Paste', accel: 'Ctrl+V', run: () => menuAction(doPaste) },
          { label: 'Delete', accel: 'Del', run: () => menuAction(doDelete) },
          { sep: true },
          ...(snip.engine === 'ansible' ? [
            { label: 'Play header / wrap in play…', run: () => { setMenu(null); setPlayOpen(true) } },
            { label: `Insert building block…`, run: () => { setMenu(null); setTaskOpen(true) } },
            { sep: true },
          ] : [
            { label: `Insert ${snip.verb.toLowerCase()}…`, run: () => { setMenu(null); setTaskOpen(true) } },
            { sep: true },
          ]),
          { label: 'Select all', accel: 'Ctrl+A', run: () => menuAction((ed) => { ed.setSelection(ed.getModel().getFullModelRange()); ed.focus() }) },
          { label: 'Command palette', accel: 'F1', run: () => menuAction((ed) => { ed.focus(); ed.trigger('menu', 'editor.action.quickCommand') }) },
        ]} />}
    </>
  )
}

// A brand-styled right-click menu for the editor. Replaces Monaco's stock menu
// (which, in a browser, omits Paste and can't be themed) with Cut/Copy/Paste
// driven by the async Clipboard API. Closes on outside click, Escape, or scroll.
function EditorMenu({ at, items, onClose }) {
  useEffect(() => {
    const close = () => onClose()
    window.addEventListener('mousedown', close)
    window.addEventListener('scroll', close, true)
    const onKey = (e) => { if (e.key === 'Escape') onClose() }
    window.addEventListener('keydown', onKey)
    return () => { window.removeEventListener('mousedown', close); window.removeEventListener('scroll', close, true); window.removeEventListener('keydown', onKey) }
  }, [onClose])
  const x = Math.min(at.x, window.innerWidth - 210)
  const y = Math.min(at.y, window.innerHeight - 220)
  return (
    <div className="ctx-menu" style={{ left: x, top: y }} onMouseDown={(e) => e.stopPropagation()} onContextMenu={(e) => e.preventDefault()}>
      {items.map((it, i) => it.sep
        ? <div key={i} className="ctx-sep" />
        : <button key={i} className="ctx-item" onClick={it.run}>
            <span>{it.label}</span>{it.accel && <span className="ctx-accel">{it.accel}</span>}
          </button>)}
    </div>
  )
}

// Play scaffolding: turn a bare task list into a runnable playbook (a play needs
// hosts + tasks). Targets are picked from the operator's inventories (the group
// names their hosts carry) so you don't have to remember them. "Wrap this file"
// nests the whole file's tasks under the header; "Insert header" drops one at the
// cursor for a second play.
function PlayModal({ targets, hasContent, onClose, onWrap, onInsert }) {
  const [name, setName] = useState('Configure hosts')
  const [hosts, setHosts] = useState(targets[0] || 'all')
  const [custom, setCustom] = useState('')
  const [become, setBecome] = useState(true)
  const [gather, setGather] = useState(true)
  const opts = () => ({ name, hosts: hosts === '__custom' ? (custom.trim() || 'all') : hosts, become, gather })

  return (
    <Modal title="Play — target hosts & structure" onClose={onClose}>
      <div className="muted">A playbook is one or more <b>plays</b>; each play points <span className="mono">hosts:</span> at part of your inventory and runs <span className="mono">tasks:</span>. Pick a target and SLEP writes the header.</div>
      <Field label="Play name"><input value={name} onChange={(e) => setName(e.target.value)} autoFocus /></Field>
      <Field label="Target hosts (from your inventories)">
        <select value={hosts} onChange={(e) => setHosts(e.target.value)}>
          {targets.map((t) => <option key={t} value={t}>{t}</option>)}
          <option value="__custom">Custom pattern…</option>
        </select>
      </Field>
      {hosts === '__custom' && <Field label="Pattern (group, host, or wildcard)"><input value={custom} onChange={(e) => setCustom(e.target.value)} placeholder="web:&prod, db-*, 10.0.0.5" /></Field>}
      <div className="row" style={{ gap: 16, marginTop: 4 }}>
        <label className="row" style={{ gap: 7 }}><input type="checkbox" checked={become} onChange={(e) => setBecome(e.target.checked)} style={{ width: 'auto' }} /> become (sudo)</label>
        <label className="row" style={{ gap: 7 }}><input type="checkbox" checked={gather} onChange={(e) => setGather(e.target.checked)} style={{ width: 'auto' }} /> gather_facts</label>
      </div>
      <div className="row" style={{ gap: 8, marginTop: 10 }}>
        <div className="spacer" />
        <button className="ghost" onClick={() => onInsert(opts())}>Insert header at cursor</button>
        <button className="primary" disabled={!hasContent} title={hasContent ? '' : 'Nothing to wrap yet'} onClick={() => onWrap(opts())}>Wrap this file in a play</button>
      </div>
      {!hasContent && <div className="faint" style={{ fontSize: 12 }}>Add tasks first, then “Wrap this file” to make them runnable — or just insert a header to start from the top.</div>}
    </Modal>
  )
}

// Starter templates so a fresh project can bootstrap any engine — you pick the
// kind and get a runnable skeleton, instead of a blank file you have to know how to
// fill. Each is [label, default path, content].
const FILE_TEMPLATES = [
  ['Ansible playbook', 'site.yml',
    '---\n- name: Configure hosts\n  hosts: all\n  become: true\n  tasks:\n' +
    '    - name: Ping the host\n      ansible.builtin.ping:\n'],
  ['Terraform', 'main.tf',
    '# Terraform — run with the Terraform/OpenTofu engine (plan / apply / destroy).\n' +
    '# For libvirt/cloud VMs, “Create infrastructure” in Projects scaffolds a full,\n' +
    '# working project; this is a blank starting point.\n\n' +
    'terraform {\n  required_providers {\n    # e.g. libvirt = { source = "dmacvicar/libvirt", version = "~> 0.7.0" }\n  }\n}\n'],
  ['Empty file', '', ''],
]

function NewFile({ project, onClose, onCreated }) {
  const [p, setP] = useState('')
  const [tpl, setTpl] = useState(null)   // index into FILE_TEMPLATES, or null
  const { wrap, node } = useErr()
  const create = (path, content) => wrap(async () => {
    if (!path.trim()) throw new Error('Enter a file path.')
    await api(`projects/${project.id}/file`, { method: 'POST', json: { path: path.trim(), type: 'file', content: content || '' } })
    onCreated(path.trim())
  })
  return (
    <Modal title="New file" onClose={onClose}>
      <div className="muted" style={{ marginBottom: 8, fontSize: 13 }}>Start from a template, or make an empty file.</div>
      <div className="col" style={{ gap: 6, marginBottom: 12 }}>
        {FILE_TEMPLATES.map(([label, path, content], i) => (
          <button key={label} className={'ghost' + (tpl === i ? ' active' : '')} style={{ justifyContent: 'flex-start' }}
            onClick={() => { setTpl(i); setP(path) }}>{label}{path ? <span className="faint" style={{ marginLeft: 8 }}>{path}</span> : null}</button>
        ))}
      </div>
      <Field label="Path"><input value={p} onChange={(e) => setP(e.target.value)} autoFocus placeholder="site.yml, main.tf, states/web.sls" /></Field>
      {node}
      <button className="primary" onClick={() => create(p, tpl != null ? FILE_TEMPLATES[tpl][2] : '')}>Create</button>
    </Modal>
  )
}

function RenameFile({ from, onClose, onRename }) {
  const [to, setTo] = useState(from)
  const { wrap, node } = useErr()
  const submit = () => wrap(async () => {
    const t = to.trim()
    if (!t) throw new Error('Enter a new name.')
    if (t === from) { onClose(); return }
    await onRename(t)
  })
  return (
    <Modal title={`Rename ${from}`} onClose={onClose}>
      <Field label="New name / path"><input value={to} autoFocus onChange={(e) => setTo(e.target.value)}
        onKeyDown={(e) => { if (e.key === 'Enter') submit() }} placeholder="new-name.yml or path/to/file.yml" /></Field>
      <div className="muted">Include a path to move it (e.g. <span className="mono">roles/web/tasks.yml</span>).</div>
      {node}
      <button className="primary" onClick={submit}>Rename</button>
    </Modal>
  )
}

// Full git-ops for a project: status, stage-all commit, push/pull to a remote
// (with an encrypted token), branch create/checkout, and a recent-commits log.
function GitPanel({ project, onClose, onChanged }) {
  const [st, setSt] = useState(null)        // null = loading
  const [log, setLog] = useState([])
  const [branches, setBranches] = useState([])
  const [msg, setMsg] = useState('')
  const [newBranch, setNewBranch] = useState('')
  const [url, setUrl] = useState('')
  const [token, setToken] = useState('')
  const [busy, setBusy] = useState('')
  const [flash, setFlash] = useState('')
  const { wrap, node, setErr } = useErr()
  const base = `projects/${project.id}/git`

  const refresh = async () => {
    const s = await api(`${base}/status`)
    setSt(s); setUrl(s.remote || '')
    if (s.repo) {
      api(`${base}/log`).then((d) => setLog(d.commits)).catch(() => {})
      api(`${base}/branches`).then((d) => setBranches(d.branches)).catch(() => {})
    }
  }
  useEffect(() => { refresh().catch((e) => setErr(e.message)) }, [])

  const act = (label, fn) => wrap(async () => {
    setBusy(label); setFlash('')
    try { const r = await fn(); if (r && r.output) setFlash(r.output); await refresh(); onChanged && onChanged() }
    finally { setBusy('') }
  })

  if (st === null) return <Modal title="Git" onClose={onClose}><div className="muted">Loading…</div>{node}</Modal>

  if (!st.repo) return (
    <Modal title={`Git — ${project.name}`} onClose={onClose}>
      <div className="muted">This project isn’t under version control yet.</div>
      {node}
      <button className="primary" disabled={busy} onClick={() => act('init', () => api(`${base}/init`, { method: 'POST' }))}>Initialize git repository</button>
    </Modal>
  )

  const changed = st.files || []
  return (
    <Modal title={`Git — ${project.name}`} onClose={onClose} wide>
      <div className="row" style={{ gap: 10, alignItems: 'center', flexWrap: 'wrap' }}>
        <span className="pill">⋔ {st.branch}</span>
        {st.ahead > 0 && <span className="pill" title="commits to push">↑ {st.ahead}</span>}
        {st.behind > 0 && <span className="pill" title="commits to pull">↓ {st.behind}</span>}
        <select value="" onChange={(e) => e.target.value && act('checkout', () => api(`${base}/checkout`, { method: 'POST', json: { branch: e.target.value } }))}>
          <option value="">Switch branch…</option>
          {branches.filter((b) => b !== st.branch).map((b) => <option key={b} value={b}>{b}</option>)}
        </select>
        <input style={{ width: 150 }} placeholder="new branch…" value={newBranch} onChange={(e) => setNewBranch(e.target.value)} />
        <button className="ghost sm" disabled={busy || !newBranch.trim()} onClick={() => act('checkout', async () => { const r = await api(`${base}/checkout`, { method: 'POST', json: { branch: newBranch.trim(), create: true } }); setNewBranch(''); return r })}>Create</button>
        <div className="spacer" />
        <button className="ghost sm" disabled={busy || !st.remote} onClick={() => act('pull', () => api(`${base}/pull`, { method: 'POST' }))}>{busy === 'pull' ? 'Pulling…' : `↓ Pull`}</button>
        <button className="ghost sm" disabled={busy || !st.remote} onClick={() => act('push', () => api(`${base}/push`, { method: 'POST' }))}>{busy === 'push' ? 'Pushing…' : `↑ Push`}</button>
      </div>

      <div className="git-cols">
        <div className="job-col">
          <div className="pane-title">Changes ({changed.length})</div>
          <div style={{ maxHeight: '34vh', overflow: 'auto', border: '1px solid var(--line)', borderRadius: 8 }}>
            {changed.length === 0 ? <div className="muted" style={{ padding: 10 }}>Working tree clean.</div>
              : changed.map((f) => (
                <div key={f.path} className="row" style={{ gap: 8, padding: '4px 10px', borderBottom: '1px solid var(--line)' }}>
                  <span className="mono" style={{ width: 26, color: f.untracked ? 'var(--warn)' : 'var(--accent2)' }}>{(f.x + f.y).trim() || '•'}</span>
                  <span className="mono" style={{ fontSize: 12 }}>{f.path}</span>
                </div>
              ))}
          </div>
          <Field label="Commit message"><input value={msg} onChange={(e) => setMsg(e.target.value)} placeholder="what changed" /></Field>
          <button className="primary" disabled={busy || changed.length === 0 || !msg.trim()}
            onClick={() => act('commit', async () => { const r = await api(`${base}/commit`, { method: 'POST', json: { message: msg.trim() } }); setMsg(''); return r })}>{busy === 'commit' ? 'Committing…' : `Commit all (${changed.length})`}</button>
        </div>

        <div className="job-col">
          <div className="pane-title">Remote</div>
          <Field label="Remote URL (origin)"><input value={url} onChange={(e) => setUrl(e.target.value)} placeholder="https://github.com/org/repo.git" /></Field>
          <Field label={st.has_token ? 'Access token (set — leave blank to keep)' : 'Access token (for private push/pull)'}>
            <input type="password" value={token} autoComplete="off" onChange={(e) => setToken(e.target.value)} placeholder="ghp_… / gitlab PAT" />
          </Field>
          <button className="ghost sm" disabled={busy} onClick={() => act('remote', () => api(`${base}/remote`, { method: 'POST', json: { url: url.trim(), ...(token ? { token } : {}) } }).then((r) => { setToken(''); return r }))}>Save remote</button>
          <div className="pane-title" style={{ marginTop: 12 }}>Recent commits</div>
          <div style={{ maxHeight: '24vh', overflow: 'auto' }}>
            {log.length === 0 ? <div className="muted">No commits yet.</div>
              : log.map((c) => (
                <div key={c.hash} className="row" style={{ gap: 8, fontSize: 12, padding: '2px 0' }}>
                  <span className="mono" style={{ color: 'var(--accent)' }}>{c.hash}</span>
                  <span style={{ flex: 1, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{c.subject}</span>
                  <span className="faint">{c.when}</span>
                </div>
              ))}
          </div>
        </div>
      </div>

      {flash && (
        <>
          <div className="row" style={{ marginTop: 8, justifyContent: 'flex-end' }}>
            <CopyButton text={() => flash} label="Copy output" title="Copy this output" />
          </div>
          <pre className="log" style={{ marginTop: 4, maxHeight: '18vh' }}>{flash}</pre>
        </>
      )}
      {node}
    </Modal>
  )
}

// Insert-task palette. To keep ~13 categories from crowding the dialog, it's
// category-first: a left rail of groups, and only the selected group's tasks on
// the right. Typing in the search box switches to a flat, cross-category result
// list (grouped by category) so nothing is buried behind a click.
function TaskPalette({ groups: SNIPPET_GROUPS, verb = 'Task', onClose, onInsert }) {
  const [q, setQ] = useState('')
  const [cat, setCat] = useState(SNIPPET_GROUPS[0].group)
  const needle = q.trim().toLowerCase()
  const searching = needle.length > 0

  // Search mode: flatten matches across every group, keep group labels.
  const matches = SNIPPET_GROUPS.map((g) => ({
    ...g,
    items: g.items.filter((it) => it.name.toLowerCase().includes(needle) || (it.search || '').includes(needle)),
  })).filter((g) => g.items.length)

  const active = SNIPPET_GROUPS.find((g) => g.group === cat) || SNIPPET_GROUPS[0]
  const Task = (it) => (
    <button key={it.name} className="ghost" style={{ display: 'block', width: '100%', textAlign: 'left', marginBottom: 4 }}
      onClick={() => onInsert(it.yaml)}>{it.name}</button>
  )

  return (
    <Modal title={`Insert ${verb.toLowerCase()}`} onClose={onClose} wide>
      <input autoFocus placeholder={`Search ${verb.toLowerCase()}s…`}
        value={q} onChange={(e) => setQ(e.target.value)} />
      {searching ? (
        <div style={{ maxHeight: '56vh', overflow: 'auto', marginTop: 8 }}>
          {matches.length === 0 && <div className="muted" style={{ padding: 8 }}>No matching tasks.</div>}
          {matches.map((g) => (
            <div key={g.group} style={{ marginBottom: 8 }}>
              <div className="faint" style={{ fontSize: 12, margin: '8px 2px 4px' }}>{g.group}</div>
              {g.items.map(Task)}
            </div>
          ))}
        </div>
      ) : (
        <div className="task-palette" style={{ marginTop: 8 }}>
          <div className="tp-cats">
            {SNIPPET_GROUPS.map((g) => (
              <button key={g.group} className={'tp-cat' + (g.group === cat ? ' active' : '')}
                onClick={() => setCat(g.group)}>
                {g.group}<span className="faint" style={{ fontSize: 11 }}> {g.items.length}</span>
              </button>
            ))}
          </div>
          <div className="tp-items">
            <div className="faint" style={{ fontSize: 12, margin: '2px 2px 6px' }}>{active.group}</div>
            {active.items.map(Task)}
          </div>
        </div>
      )}
      <div className="faint" style={{ fontSize: 12, marginTop: 6 }}>Inserts at the cursor. Adjust indentation to match your file.</div>
    </Modal>
  )
}

// Small name-only dialog — used for the inline "＋ New inventory…" in the Run and
// pipeline inventory pickers, so you can make one without leaving the flow.
function NameModal({ title, label, placeholder, onClose, onSubmit }) {
  const [v, setV] = useState('')
  const { wrap, node } = useErr()
  const go = () => wrap(async () => { await onSubmit(v) })
  return (
    <Modal title={title} onClose={onClose}>
      <Field label={label}><input autoFocus value={v} placeholder={placeholder}
        onChange={(e) => setV(e.target.value)} onKeyDown={(e) => { if (e.key === 'Enter' && v.trim()) go() }} /></Field>
      {node}
      <button className="primary" disabled={!v.trim()} onClick={go}>Create</button>
    </Modal>
  )
}

// Target picker for Ansible: a real dropdown that always lists every
// matching file in the project (a bare <datalist> filters its options by the
// text already in the box, so a pre-filled "main.yml" hides the rest). The
// dropdown shows the full list whenever the project has files — even when the
// current value isn't one of them (it appears as the selected option, with every
// project file listed below it). "✎ Custom path…" swaps to a free text input for
// an arbitrary path; the ▾ button switches back to the list.
function FileTarget({ value, onChange, files, placeholder }) {
  const [custom, setCustom] = useState(false)
  const inList = files.includes(value)
  if (custom || files.length === 0) {
    return (
      <span className="row" style={{ gap: 4, flex: 1 }}>
        <input value={value} onChange={(e) => onChange(e.target.value)} placeholder={placeholder} style={{ flex: 1 }} autoFocus />
        {files.length > 0 && <button type="button" className="ghost sm" title="Pick from the project's files" onClick={() => setCustom(false)}>▾ list</button>}
      </span>
    )
  }
  return (
    <select value={value} title="Playbook / state to run"
      onChange={(e) => { if (e.target.value === '__custom') setCustom(true); else onChange(e.target.value) }}>
      {!value && <option value="">Select a file…</option>}
      {!inList && value && <option value={value}>{value}</option>}
      {files.map((p) => <option key={p} value={p}>{p}</option>)}
      <option value="__custom">✎ Custom path…</option>
    </select>
  )
}

// One Ansible step, several playbooks. REPORTED against the Run pipeline dialog,
// which needed a whole row per playbook -- engine, target, inventory, credential,
// options -- when the only thing that differed was the filename:
//
//   "There should definitely be a way to run several playbooks in the same
//    pipeline without having to this"
//
// Each playbook still becomes ITS OWN RUN, sharing this row's inventory,
// credential and options. That is deliberate and was chosen over one
// `ansible-playbook a.yml b.yml` invocation: it keeps a column in the run
// graphic, a log, and a pass/fail per playbook, which is exactly what the
// repeated rows gave. Only the typing goes away.
//
// Ansible only -- the backend expands `targets` for that engine alone, so
// offering it for molecule would promise something that never happens.
function PlaybookTargets({ value, onChange, files, placeholder }) {
  const list = (Array.isArray(value) && value.length) ? value : [value || '']
  const set = (i, v) => onChange(list.map((x, j) => (j === i ? v : x)))
  const del = (i) => onChange(list.filter((_, j) => j !== i))
  return (
    <span style={{ display: 'flex', flexDirection: 'column', gap: 4, flex: '1 1 auto', minWidth: 0 }}>
      {list.map((pb, i) => (
        <span className="row" key={i} style={{ gap: 4 }}>
          {list.length > 1 && <span className="faint" style={{ fontSize: 11, width: 14 }}>{i + 1}.</span>}
          <FileTarget value={pb} onChange={(v) => set(i, v)} files={files} placeholder={placeholder} />
          {list.length > 1 && (
            <button type="button" className="ghost sm" title={`Remove ${pb || 'this playbook'}`}
                    onClick={() => del(i)}>✕</button>
          )}
        </span>
      ))}
      <button type="button" className="ghost sm" style={{ alignSelf: 'flex-start' }}
              title="Run another playbook in this step — same inventory, credential and options. Each one still becomes its own run."
              onClick={() => onChange([...list, ''])}>＋ playbook</button>
    </span>
  )
}

export function RunModal({ project, currentFile, onClose, onLaunched, initial }) {
  const ini = initial || {}
  const [engine, setEngine] = useState(ini.engine || 'ansible')
  const [target, setTarget] = useState(ini.target || currentFile || 'site.yml')
  const [invs, setInvs] = useState([]); const [creds, setCreds] = useState([])
  const [inv, setInv] = useState(ini.inventory_id ? String(ini.inventory_id) : '')
  const [newInvOpen, setNewInvOpen] = useState(false)
  const [cred, setCred] = useState(ini.credential_id ? String(ini.credential_id) : '')
  const [vars, setVars] = useState('')       // KEY=value per line
  const [tfTool, setTfTool] = useState(ini.tool || 'terraform')   // terraform | tofu
  const [becomePw, setBecomePw] = useState('')   // per-run sudo override
  const [limit, setLimit] = useState(ini.limit || '')          // --limit
  const [startAt, setStartAt] = useState(ini.start_at_task || '')  // --start-at-task
  // THE REST OF WHAT THE BACKEND ALREADY TAKES. POST /runs has accepted tags,
  // skip_tags, check, diff, force_handlers and verbosity for as long as
  // build_options has validated them -- only a saved job template had fields for
  // them, so an ad-hoc run could not select a tag it had just been taught to
  // write (there is a `tags` building block), and could not be dry-run at all.
  const [tags, setTags] = useState(ini.tags || '')
  const [skipTags, setSkipTags] = useState(ini.skip_tags || '')
  const [check, setCheck] = useState(!!ini.check)
  const [diff, setDiff] = useState(!!ini.diff)
  const [forceHandlers, setForceHandlers] = useState(!!ini.force_handlers)
  const [verbosity, setVerbosity] = useState(String(ini.verbosity || 0))
  const [idempotence, setIdempotence] = useState(!!ini.idempotence)
  const [forks, setForks] = useState(String(ini.forks || ''))
  const [pyInterp, setPyInterp] = useState(ini.python_interpreter || '')
  const [bootstrapPy, setBootstrapPy] = useState(ini.bootstrap_python !== false)
  const [optsOpen, setOptsOpen] = useState(
    !!(ini.tags || ini.skip_tags || ini.check || ini.diff || ini.force_handlers
       || ini.verbosity || ini.idempotence || ini.forks || ini.python_interpreter))
  const startTasks = ini.tasks || []           // task names for the start-at dropdown
  const [files, setFiles] = useState([])       // project files → target autocomplete
  // In a project that BUILDS infrastructure the thing to run is Terraform, not a
  // playbook. Only when the caller named no engine; a prefilled Run (re-run, or
  // "run this playbook") keeps what it was given. The [engine] effect below then
  // sets the target to plan, which is the right default for a single run -- it
  // shows what would change without creating anything.
  const freshEngine = useRef(!ini.engine)
  const startWithTerraform = () => {
    if (!freshEngine.current) return
    freshEngine.current = false
    setEngine('terraform')
  }
  const { wrap, node } = useErr()

  // Parse the KEY=value textarea into an object (blank lines / #comments ignored).
  const parseVars = () => {
    const out = {}
    for (const raw of vars.split('\n')) {
      const line = raw.trim()
      if (!line || line.startsWith('#')) continue
      const i = line.indexOf('=')
      if (i > 0) out[line.slice(0, i).trim()] = line.slice(i + 1).trim()
    }
    return out
  }

  // Load inventories; also called on dropdown focus so an inventory created since
  // the modal opened (e.g. in Infrastructure) shows up without reopening.
  // DEFAULT TO ONE OF THIS PROJECT'S INVENTORIES, never to whatever inventory
  // happens to sort first across the whole installation. `api('inventories')`
  // is unscoped on purpose -- you may deliberately target another project's
  // hosts -- but it must not be the default, and `d.inventories[0]` was.
  const loadInvs = () => api('inventories').then((d) => { setInvs(d.inventories); setInv((cur) => cur || defaultInventoryId(d.inventories, project.id)) })
  useEffect(() => { loadInvs() }, [])
  // Default the SSH credential to the ACCOUNT this project's VMs were built with —
  // the deploy credential set in ⚙ Access (or SLEP's managed key) — so Ansible and
  // authenticate as the same account cloud-init created, with no re-picking.
  useEffect(() => {
    api('credentials').then((d) => {
      setCreds(d.credentials)
      if (ini.credential_id || !project?.id) return
      api('infra').then((f) => {
        const row = (f.infra || []).find((x) => x.project_id === project.id)
        if (!row) return
        startWithTerraform()
        const managed = (d.credentials || []).find((c) => c.name === 'SLEP managed key')
        const def = row.login_credential_id || row.deploy_credential_id || (managed && managed.id)
        if (def) setCred((cur) => cur || String(def))
      }).catch(() => {})
    })
  }, [])   // eslint-disable-line
  useEffect(() => { if (project?.id) api(`projects/${project.id}/files`)
    .then((d) => {
      const list = (d.files || []).filter((f) => f.type === 'file').map((f) => f.path)
      setFiles(list)
      // Hand-written Terraform: a project can hold .tf files without ever having
      // been registered as infrastructure, and it still builds infra. Whichever
      // signal lands first wins; the ref makes the other a no-op.
      if (list.some((x) => x.endsWith('.tf'))) startWithTerraform()
    }).catch(() => {}) }, [project?.id])
  const targetFiles = files.filter((p) => p.endsWith('.yml') || p.endsWith('.yaml'))
  const firstEngine = useRef(true)
  useEffect(() => {
    if (firstEngine.current) { firstEngine.current = false; return }   // keep a pre-filled target
    if (engine === 'terraform') setTarget('plan')
    else setTarget(currentFile || 'site.yml')
  }, [engine])

  const needsInv = engine !== 'terraform'
  return (
    <Modal title="Run" onClose={onClose}>
      <Field label="Engine">
        <select value={engine} onChange={(e) => setEngine(e.target.value)}>
          <option value="ansible">Ansible — playbook</option>
          <option value="terraform">Terraform — plan / apply / destroy</option>
        </select>
      </Field>
      {engine === 'terraform' && (
        <Field label="Tool">
          <select value={tfTool} onChange={(e) => setTfTool(e.target.value)}>
            <option value="terraform">Terraform</option>
            <option value="tofu">OpenTofu (tofu)</option>
          </select>
        </Field>
      )}
      <Field label={engine === 'ansible' ? 'Playbook path' : engine === 'terraform' ? 'Action' : 'State (or “highstate”)'}>
        {engine === 'terraform'
          ? <select value={target} onChange={(e) => setTarget(e.target.value)}
                    title="Terraform runs the whole project directory, not one file -- main.tf, variables.tf and outputs.tf are read together -- so this is an action, not a file to pick. plan shows what would change and changes nothing; apply is what builds the VMs; destroy removes them."><option>plan</option><option>apply</option><option>destroy</option></select>
          : <FileTarget value={target} onChange={setTarget} files={targetFiles}
                        placeholder={'playbook.yml'} />}
      </Field>
      {needsInv && (
        <Field label="Inventory">
          <select value={inv} onFocus={loadInvs} onChange={(e) => { if (e.target.value === '__new') setNewInvOpen(true); else setInv(e.target.value) }}>
            {(invs.length === 0 || !inv) && <option value="">{invs.length === 0 ? '(no inventories — create one first)' : '(none selected)'}</option>}
            {invs.map((i) => <option key={i.id} value={i.id}>{i.name}</option>)}
            <option value="__new">＋ New inventory…</option>
          </select>
        </Field>
      )}
      <Field label={engine === 'terraform' ? 'Cloud/env credential' : 'SSH credential'}>
        <select value={cred} onChange={(e) => setCred(e.target.value)}>
          <option value="">(none)</option>
          {creds.map((c) => <option key={c.id} value={c.id}>{c.name} ({c.kind})</option>)}
        </select>
      </Field>
      <Field label={engine === 'terraform' ? 'Variables — KEY=value per line (→ -var)'
          : 'Extra vars — KEY=value per line (→ -e)'}>
        <textarea rows={3} value={vars} onChange={(e) => setVars(e.target.value)}
          placeholder={engine === 'terraform' ? 'instance_type=t3.micro' : 'env=staging'}
          style={{ fontFamily: 'ui-monospace,Menlo,monospace', fontSize: 12.5, resize: 'vertical' }} />
      </Field>
      {engine === 'ansible' && (
        <Field label="Sudo (become) password — optional">
          <SecretInput value={becomePw} onChange={(e) => setBecomePw(e.target.value)}
                       placeholder={(creds.find((c) => String(c.id) === String(cred))?.has_become)
                         ? 'credential already has one — leave blank to use it'
                         : 'a password, or secrets.NAME'} />
        </Field>
      )}
      {engine === 'ansible' && (
        <div className="row" style={{ gap: 10 }}>
          <Field label="Limit to hosts (optional → --limit)"><input value={limit} onChange={(e) => setLimit(e.target.value)} placeholder="rocky-01, web-tier" /></Field>
          <Field label="Start at task (optional → --start-at-task)">
            {startTasks.length
              ? <select value={startAt} onChange={(e) => setStartAt(e.target.value)}>
                  <option value="">(from the beginning)</option>
                  {startTasks.map((t) => <option key={t} value={t}>{t}</option>)}
                </select>
              : <input value={startAt} onChange={(e) => setStartAt(e.target.value)} placeholder="exact task name" />}
          </Field>
        </div>
      )}
      {engine === 'ansible' && (
        <details open={optsOpen} onToggle={(e) => setOptsOpen(e.currentTarget.open)}>
          <summary style={{ cursor: 'pointer', margin: '6px 0' }}>Run options</summary>
          <div className="row" style={{ gap: 10 }}>
            <Field label="Only these tags (→ --tags)">
              <input value={tags} onChange={(e) => setTags(e.target.value)} placeholder="packages,users" />
            </Field>
            <Field label="Skip these tags (→ --skip-tags)">
              <input value={skipTags} onChange={(e) => setSkipTags(e.target.value)} placeholder="slow" />
            </Field>
            <Field label="Hosts at a time (→ --forks)">
              <input value={forks} inputMode="numeric" placeholder="5 (Ansible's default)"
                onChange={(e) => setForks(e.target.value)} />
            </Field>
            {/* Sent as an extra var, which outranks the inventory -- so this is a
                run-level override, not a fourth place competing with the host's
                Vars cell, Group variables and Build infrastructure. Nothing is
                left behind when the run ends. */}
            <div className="checkrow" style={{ alignSelf: 'end' }}>
              <input id="opt_bootstrap" type="checkbox" checked={bootstrapPy}
                onChange={(e) => setBootstrapPy(e.target.checked)} />
              <label htmlFor="opt_bootstrap"
                title={'Runs SLEP\'s bootstrap play before your playbook, so a host '
                  + 'whose /usr/bin/python3 is too old for Ansible\'s modules '
                  + '(openSUSE Leap ships 3.6) is prepared instead of failing at the '
                  + 'first task. Skipped automatically when your playbook already '
                  + 'imports or contains it.'}>Prepare interpreters first</label>
            </div>
            <Field label="Python on the targets (this run only)">
              <input value={pyInterp} onChange={(e) => setPyInterp(e.target.value)}
                placeholder="empty = let Ansible pick the newest"
                title={'Overrides ansible_python_interpreter for this run only. '
                  + 'Leave empty unless Ansible picks a Python too old to run its '
                  + 'own modules. On a VM SLEP built, /usr/local/bin/python3-sysible '
                  + 'is a symlink SLEP creates at first boot pointing at the newest '
                  + 'python3 that image has.'} />
            </Field>
            <Field label="Verbosity (→ -v)">
              <select value={verbosity} onChange={(e) => setVerbosity(e.target.value)}>
                {['0', '1', '2', '3', '4'].map((v) => <option key={v} value={v}>{v === '0' ? 'normal' : '-' + 'v'.repeat(Number(v))}</option>)}
              </select>
            </Field>
          </div>
          <label className="row" style={{ gap: 6, alignItems: 'center' }}>
            <input type="checkbox" checked={check} onChange={(e) => setCheck(e.target.checked)} />
            <span>Dry run — report what would change, change nothing (--check)</span>
          </label>
          <label className="row" style={{ gap: 6, alignItems: 'center' }}>
            <input type="checkbox" checked={diff} onChange={(e) => setDiff(e.target.checked)} />
            <span>Show the diff for each changed file (--diff)</span>
          </label>
          {/* Worth its own line rather than a footnote: a handler only runs at the
              END of a play, so a playbook that fails after notifying one leaves
              the service un-restarted -- and the re-run does not notify again,
              because the task is already in the desired state. */}
          <label className="row" style={{ gap: 6, alignItems: 'center' }}>
            <input type="checkbox" checked={forceHandlers} onChange={(e) => setForceHandlers(e.target.checked)} />
            <span>Run handlers even if the play fails (--force-handlers)</span>
          </label>
          {/* Not a flag -- a second pass after the first succeeds, which must
              report no changes. The server refuses it together with a dry run
              (a check run changes nothing, so a second pass proves nothing) or
              with a start-at task (the second pass would skip the very tasks
              whose idempotence is in question), so those are disabled here
              rather than left to fail after the run has started. */}
          <label className="row" style={{ gap: 6, alignItems: 'center' }}>
            <input type="checkbox" checked={idempotence} disabled={check || !!startAt.trim()}
              onChange={(e) => setIdempotence(e.target.checked)} />
            <span className={check || startAt.trim() ? 'faint' : undefined}>
              Check idempotence — run twice, and require no changes the second time
              {check ? ' (not with a dry run)' : startAt.trim() ? ' (not with a start-at task)' : ''}
            </span>
          </label>
        </details>
      )}
      {node}
      <button className="primary" onClick={() => wrap(async () => {
        if (needsInv && !inv) throw new Error('Create and select an inventory first.')
        const extra = parseVars()
        const d = await api('runs', { method: 'POST', json: {
          project_id: project.id, kind: engine, target,
          inventory_id: needsInv ? Number(inv) : null, credential_id: cred ? Number(cred) : null,
          extra_vars: extra, become_password: engine === 'ansible' ? becomePw : '',
          limit: engine === 'ansible' ? limit.trim() : '',
          start_at_task: engine === 'ansible' ? startAt.trim() : '',
          tags: engine === 'ansible' ? tags.trim() : '',
          skip_tags: engine === 'ansible' ? skipTags.trim() : '',
          check: engine === 'ansible' && check,
          diff: engine === 'ansible' && diff,
          force_handlers: engine === 'ansible' && forceHandlers,
          verbosity: engine === 'ansible' ? Number(verbosity) || 0 : 0,
          idempotence: engine === 'ansible' && idempotence && !check && !startAt.trim(),
          forks: engine === 'ansible' ? Number(forks) || 0 : 0,
          python_interpreter: engine === 'ansible' ? pyInterp.trim() : '',
          bootstrap_python: engine === 'ansible' ? bootstrapPy : false,
          tool: engine === 'terraform' ? tfTool : '',
        } })
        onClose(); onLaunched(d.run_id)
      })}>Launch</button>
      {newInvOpen && <NameModal title="New inventory" label="Inventory name" placeholder="prod-web"
        onClose={() => setNewInvOpen(false)}
        onSubmit={async (nm) => {
          const d = await api('inventories', { method: 'POST', json: { name: nm.trim(), project_id: project.id } })
          setInvs((s) => [...s, { id: d.id, name: d.name }]); setInv(String(d.id)); setNewInvOpen(false)
        }} />}
    </Modal>
  )
}

// Run several steps in succession — the "create → configure → maintain" pipeline
// (or any order). Each step becomes a normal run; the sequence stops on the first
// failure by default. Steps run one after another on the server.
export function PipelineModal({ project, currentFile, initialSteps, initialName, saveId, stopDefault, onClose, onLaunched, onSaved }) {
  const [invs, setInvs] = useState([]); const [creds, setCreds] = useState([])
  const [controllers, setControllers] = useState([])   // connected Controllers, for the Enroll step picker
  const [envsByCtrl, setEnvsByCtrl] = useState({})     // controller_id -> [environment names], for the Enroll step
  const [stopOnFail, setStopOnFail] = useState(stopDefault !== undefined ? stopDefault : true)
  const [name, setName] = useState(initialName || '')
  // currentFile is whatever the IDE had open, which is only a sensible Ansible
  // target if it IS a playbook. Opening the pipeline with main.tf focused used to
  // pre-fill an Ansible step with main.tf -- something Ansible cannot run, and
  // which the file picker will not even offer, since it lists .yml/.yaml only.
  const blank = (over) => ({ kind: 'ansible',
    target: (/\.ya?ml$/i.test(currentFile || '') ? currentFile : 'site.yml'),
    inventory_id: '', credential_id: '', tool: 'terraform',
    vars: '', becomePw: '', limit: '', startAt: '', controller_id: '', environment: '', ...over })
  // A SAVED step arrives in the API's shape (extra_vars as an object, start_at_task,
  // numeric ids); the editor works in its own (a "KEY=value per line" box, startAt,
  // string ids for the <select>s). blank(s) alone spread the API shape straight over
  // the defaults, so every per-step variable and --start-at-task silently vanished the
  // moment a saved pipeline was opened -- and pressing Update wrote that emptied
  // version back over the saved one. Normalise instead of spreading.
  const fromSaved = (s) => {
    const o = s || {}
    const ev = o.extra_vars && typeof o.extra_vars === 'object' ? o.extra_vars : null
    const id = (v) => (v === 0 || v ? String(v) : '')
    return blank({ ...o,
      vars: o.vars !== undefined ? o.vars
        : (ev ? Object.keys(ev).map((k) => `${k}=${ev[k]}`).join('\n') : ''),
      startAt: o.startAt !== undefined ? o.startAt : (o.start_at_task || ''),
      becomePw: o.becomePw || '',   // the server strips become_password on save, by design
      inventory_id: id(o.inventory_id), credential_id: id(o.credential_id),
      controller_id: id(o.controller_id) })
  }
  // Load a Controller's environments (for the Enroll step's Environment picker), cached
  // per controller so switching back doesn't refetch. Empty list on an older Controller.
  const loadEnvs = (cid) => {
    if (!cid || envsByCtrl[cid] !== undefined) return
    api(`controllers/${cid}/environments`).then((d) => setEnvsByCtrl((m) => ({ ...m, [cid]: d.environments || [] })))
      .catch(() => setEnvsByCtrl((m) => ({ ...m, [cid]: [] })))
  }
  const [steps, setSteps] = useState(initialSteps && initialSteps.length ? initialSteps.map(fromSaved) : [blank()])
  // STEP ONE SHOULD MATCH WHAT THE PROJECT IS. A project that builds
  // infrastructure starts with apply -- a playbook run first targets hosts that
  // do not exist yet. Defaulting every pipeline to Ansible put a playbook step in
  // front of each infra build, aimed at a playbook the project does not contain:
  // an all-.tf project offers no .yml, so the picker collapses to an empty
  // free-text box labelled "playbook.yml".
  //
  // Only ever for a FRESH pipeline. A saved one is whatever its author made it,
  // and an edit must not be second-guessed -- the ref starts false whenever
  // initialSteps came in, so re-opening or editing one is never touched.
  const freshPipeline = useRef(!(initialSteps && initialSteps.length))
  // "I shouldn't have to build this pipeline every time." This dialog is where a
  // pipeline actually gets built -- and until now the IDE's copy of it could neither
  // load a saved sequence nor keep one, so the only way to re-run yesterday's build ->
  // configure was to retype it step by step. Offer the project's saved pipelines here,
  // and let this dialog save, wherever it was opened from.
  const [saved, setSaved] = useState([])
  const [editId, setEditId] = useState(saveId || null)
  const [savedNote, setSavedNote] = useState('')
  useEffect(() => {
    if (!project?.id) return
    api('pipelines')
      .then((d) => setSaved((d.pipelines || []).filter((pl) => pl.project_id === project.id)))
      .catch(() => setSaved([]))
  }, [project?.id])
  const loadSaved = (id) => {
    setSavedNote('')
    if (!id) { setEditId(null); return }
    const pl = saved.find((x) => String(x.id) === String(id))
    if (!pl) return
    // A saved sequence is its author's. Never re-nudge it to a Terraform-first step.
    freshPipeline.current = false
    setSteps((pl.steps || []).length ? pl.steps.map(fromSaved) : [blank()])
    setName(pl.name || '')
    setStopOnFail(pl.stop_on_failure !== false)
    setEditId(pl.id)
  }
  const startWithTerraform = () => {
    if (!freshPipeline.current) return
    freshPipeline.current = false
    setSteps([blank({ kind: 'terraform', target: 'apply' })])
  }
  const [openSteps, setOpenSteps] = useState(new Set())   // steps whose ⚙ options panel is expanded
  const toggleOpts = (i) => setOpenSteps((s) => { const n = new Set(s); n.has(i) ? n.delete(i) : n.add(i); return n })
  // Parse a step's "KEY=value per line" box → object (→ -var / -e)
  // test mode rides in as test=True.
  const stepVars = (st) => {
    const out = {}
    for (const raw of (st.vars || '').split('\n')) {
      const l = raw.trim(); if (!l || l.startsWith('#')) continue
      const i = l.indexOf('='); if (i > 0) out[l.slice(0, i).trim()] = l.slice(i + 1).trim()
    }
    return out
  }
  const isPseudo = (k) => k === 'inventory' || k === 'enroll'
  const payloadOf = () => steps.map((st) => ({
    kind: st.kind, target: st.target,
    inventory_id: (st.kind === 'terraform' || isPseudo(st.kind)) ? null : (st.inventory_id ? Number(st.inventory_id) : null),
    credential_id: isPseudo(st.kind) ? null : (st.credential_id ? Number(st.credential_id) : null),
    controller_id: (st.kind === 'enroll' || st.kind === 'decom') ? (st.controller_id ? Number(st.controller_id) : null) : null,
    hosts: st.kind === 'decom' ? (st.hosts || '') : '',
    environment: st.kind === 'enroll' ? (st.environment || '') : '',
    tool: st.kind === 'terraform' ? st.tool : '',
    extra_vars: stepVars(st),
    become_password: st.kind === 'ansible' ? (st.becomePw || '') : '',
    limit: st.kind === 'ansible' ? (st.limit || '').trim() : '',
    start_at_task: st.kind === 'ansible' ? (st.startAt || '').trim() : '',
  }))
  const { wrap, node, setErr } = useErr()

  const [files, setFiles] = useState([])   // project files → target autocomplete
  // Load inventories; re-called on dropdown focus so one created since the modal
  // opened (e.g. in Infrastructure, or built by a prior step) appears without reopening.
  // A STEP DEFAULTS TO THIS PROJECT'S OWN INVENTORY OR TO NOTHING.
  //
  // This used to be `d.inventories[0]` -- the first inventory on the whole
  // installation, sorted by name. A brand-new project's Ansible step silently
  // adopted an unrelated project's inventory; the auto-Inventory step then saw
  // a downstream step naming one, honoured it, and wrote the new VMs in beside
  // eight machines from a lab that no longer existed. The run reported 8/9
  // failed, all of them corpses.
  //
  // Blank is the right answer when this project has no inventory of its own:
  // the pipeline's Inventory step creates the project's inventory and points
  // the later steps at it (_build_infra_inventory), so an empty value here
  // resolves correctly and a guessed one does not.
  const loadInvs = () => api('inventories').then((d) => { setInvs(d.inventories)
    setSteps((s) => s.map((st) => ({ ...st, inventory_id: st.inventory_id || defaultInventoryId(d.inventories, project.id) }))) })
  useEffect(() => { loadInvs() }, [])
  // Connected Controllers → the Enroll step's Controller picker. Default the first
  // enroll step to the only/first Controller so a single-Controller setup needs no pick.
  useEffect(() => { api('controllers').then((d) => {
    const cs = d.controllers || []; setControllers(cs)
    if (cs[0]) setSteps((s) => s.map((st) => (st.kind === 'enroll' || st.kind === 'decom')
      ? { ...st, controller_id: st.controller_id || String(cs[0].id) } : st))
    // Prefetch environments for any enroll step's controller so its picker is ready.
    for (const st of steps) if (st.kind === 'enroll') loadEnvs(st.controller_id || (cs[0] && String(cs[0].id)))
  }).catch(() => {}) }, [])   // eslint-disable-line
  // Default each Ansible step's credential to the account this project's VMs
  // were built with (⚙ Access deploy credential, or SLEP's managed key), so the
  // whole cadence authenticates as one account with no per-step re-picking.
  useEffect(() => {
    api('credentials').then((d) => {
      setCreds(d.credentials)
      if (!project?.id) return
      api('infra').then((f) => {
        const row = (f.infra || []).find((x) => x.project_id === project.id)
        if (!row) return
        // Registered infrastructure -- the record the rest of the infra UI reads.
        // Authoritative, and free: this call was already being made to find the
        // project's deploy credential.
        startWithTerraform()
        const managed = (d.credentials || []).find((c) => c.name === 'SLEP managed key')
        const def = row.login_credential_id || row.deploy_credential_id || (managed && managed.id)
        if (def) setSteps((s) => s.map((st) => st.kind === 'ansible'
          ? { ...st, credential_id: st.credential_id || String(def) } : st))
      }).catch(() => {})
    })
  }, [])   // eslint-disable-line
  useEffect(() => { if (project?.id) api(`projects/${project.id}/files`)
    .then((d) => {
      const list = (d.files || []).filter((f) => f.type === 'file').map((f) => f.path)
      setFiles(list)
      // Hand-written Terraform: a project can hold .tf files without ever having
      // been registered as infrastructure, and it still builds infra. Whichever
      // signal lands first wins; the ref makes the other a no-op.
      if (list.some((x) => x.endsWith('.tf'))) startWithTerraform()
    }).catch(() => {}) }, [project?.id])
  // Files that make sense as a run target for each engine — playbooks for Ansible,
  // offered as a datalist so the target is picked, not typed.
  const filesFor = (kind) => files.filter((p) => p.endsWith('.yml') || p.endsWith('.yaml'))

  const [newInvStep, setNewInvStep] = useState(null)   // step index awaiting a new inventory
  const invChange = (i, val) => { if (val === '__new') setNewInvStep(i); else upd(i, { inventory_id: val }) }
  const createInv = async (name) => {
    const d = await api('inventories', { method: 'POST', json: { name: name.trim(), project_id: project.id } })
    setInvs((s) => [...s, { id: d.id, name: d.name }])
    if (newInvStep != null) upd(newInvStep, { inventory_id: String(d.id) })
    setNewInvStep(null)
  }
  // Editing the sequence invalidates whatever the last attempt complained about.
  // useErr clears only on the NEXT wrap(), so a failed Run left its error parked
  // directly above the Save button, where it reads as Save's own output -- and Save
  // is disabled until the sequence is named, so clicking it ran nothing and cleared
  // nothing. Reported twice as "the save button isn't working", over a message that
  // belonged to a Run attempt several edits earlier.
  const upd = (i, patch) => { setErr(''); setSteps((s) => s.map((st, j) => (j === i ? { ...st, ...patch } : st))) }
  const add = () => { setErr(''); setSteps((s) => [...s, blank({ inventory_id: defaultInventoryId(invs, project.id) })]) }
  // An earlier Inventory step fills this in at run time, so "nothing selected"
  // is a real answer here and the dropdown has to say which kind it is.
  const invFromStep = (i) => steps.slice(0, i).some((st) => st.kind === 'inventory')
  const del = (i) => setSteps((s) => (s.length > 1 ? s.filter((_, j) => j !== i) : s))
  const move = (i, d) => setSteps((s) => { const a = [...s]; const j = i + d; if (j < 0 || j >= a.length) return a;[a[i], a[j]] = [a[j], a[i]]; return a })
  const defTarget = (k) => (k === 'terraform' ? 'apply' : k === 'inventory' ? 'from VMs' : k === 'enroll' ? '→ Controller' : k === 'decom' ? '← Controller' : 'site.yml')

  return (
    <Modal title="Run pipeline" onClose={onClose} wide>
      <div className="faint" style={{ fontSize: 12, marginBottom: 8 }}>Steps run one after another — a common pipeline is build (Terraform/OpenTofu) → configure (Ansible). Keeping hosts in that state afterwards is Sysible Baseline's job.</div>
      {saved.length > 0 && (
        <Field label="Start from a saved pipeline">
          <select value={editId ? String(editId) : ''} onChange={(e) => loadSaved(e.target.value)}
                  title="Load a sequence you already built instead of retyping it. Editing it here and pressing Update overwrites the saved one.">
            <option value="">(build a new sequence)</option>
            {saved.map((pl) => (
              <option key={pl.id} value={pl.id}>
                {pl.name} — {(pl.steps || []).length} step{(pl.steps || []).length === 1 ? '' : 's'}
              </option>
            ))}
          </select>
        </Field>
      )}
      <div className="pipe-scroll">
      <div className="pipe-inner">
      <div className="pipe-head">
        <span className="pipe-n-spacer" />
        <span style={{ width: 130 }}>Engine</span>
        <span style={{ flex: 1 }}>Target</span>
        <span style={{ width: 150 }}>Inventory / tool</span>
        <span style={{ width: 130 }}>Credential</span>
        <span className="pipe-actions-spacer" />
      </div>
      {steps.map((st, i) => (
        <React.Fragment key={i}>
        <div className="pipe-step">
          <span className="pipe-n">{i + 1}</span>
          <select value={st.kind} onChange={(e) => upd(i, { kind: e.target.value, target: defTarget(e.target.value) })} style={{ width: 130 }}>
            <option value="ansible">Ansible</option>
            <option value="terraform">Terraform</option>
            <option value="inventory">Inventory (from VMs)</option>
            <option value="enroll">Enroll → Controller</option>
            <option value="decom">Decom ← Controller</option>
          </select>
          {st.kind === 'inventory'
            ? <span className="muted" style={{ flex: 1, fontSize: 12.5 }}>Reads the applied VMs into this project’s inventory, then points the Ansible steps below at it.</span>
            : st.kind === 'enroll'
            ? (<>
                <select value={st.controller_id || ''}
                        onChange={(e) => { upd(i, { controller_id: e.target.value, environment: '' }); loadEnvs(e.target.value) }}
                        onFocus={() => loadEnvs(st.controller_id)}
                        title="Controller to enroll the applied VMs into" style={{ flex: '1 1 auto', minWidth: 0 }}>
                  {controllers.length === 0 && <option value="">(no connected Controller — connect one first)</option>}
                  {controllers.map((c) => <option key={c.id} value={c.id}>{c.name}</option>)}
                </select>
                <select value={st.environment || ''} onChange={(e) => upd(i, { environment: e.target.value })}
                        onFocus={() => loadEnvs(st.controller_id)}
                        title="Controller environment the VMs enroll into" style={{ width: 150 }}>
                  <option value="">(unassigned)</option>
                  {(envsByCtrl[st.controller_id] || []).map((n) => <option key={n} value={n}>{n}</option>)}
                  {st.environment && !(envsByCtrl[st.controller_id] || []).includes(st.environment) && <option value={st.environment}>{st.environment}</option>}
                </select>
                <span className="muted" style={{ width: 130, fontSize: 11 }}>
                  Self-enrolls each VM into this Controller environment. Place after Apply.
                </span>
              </>)
            : st.kind === 'decom'
            ? (<>
                <select value={st.controller_id || ''}
                        onChange={(e) => upd(i, { controller_id: e.target.value })}
                        title="Controller to remove this project's machines from"
                        style={{ flex: '1 1 auto', minWidth: 0 }}>
                  {controllers.length === 0 && <option value="">(no connected Controller — connect one first)</option>}
                  {controllers.map((c) => <option key={c.id} value={c.id}>{c.name}</option>)}
                </select>
                <input value={st.hosts || ''} onChange={(e) => upd(i, { hosts: e.target.value })}
                       placeholder="host names (blank = this project's machines)"
                       title="Machines to remove from the Controller, one per line or comma-separated. Leave blank to use the ones this project built — which is the only option that can reach a machine destroyed outside SLEP."
                       style={{ flex: '1 1 auto', minWidth: 0 }} />
                <span className="muted" style={{ width: 240, fontSize: 11 }}>
                  Removes these from the Controller; Connect drops them when it next
                  mirrors it, within about a minute. Place it
                  <b> before</b> Destroy — after one the inventory is already empty, and
                  the destroy has disenrolled what it removed.
                </span>
              </>)
            : (<>
                {st.kind === 'terraform'
                  ? <select value={st.target} onChange={(e) => upd(i, { target: e.target.value })} title="Terraform runs the whole project directory, not one file -- main.tf, variables.tf and outputs.tf are read together -- so this is an action, not a file to pick. plan shows what would change and changes nothing; apply is what builds the VMs; destroy removes them." style={{ flex: '1 1 auto', minWidth: 0 }}><option>plan</option><option>apply</option><option>destroy</option></select>
                  : st.kind === 'ansible'
                    ? <PlaybookTargets
                        value={(st.targets && st.targets.length) ? st.targets : (st.target ? [st.target] : [''])}
                        onChange={(l) => upd(i, { targets: l, target: l[0] || '' })}
                        files={filesFor(st.kind)} placeholder={'playbook.yml'} />
                    : <FileTarget value={st.target} onChange={(v) => upd(i, { target: v })} files={filesFor(st.kind)}
                                  placeholder={'playbook.yml'} />}
                {st.kind === 'terraform'
                  ? <select value={st.tool} onChange={(e) => upd(i, { tool: e.target.value })} title="Tool" style={{ width: 150 }}><option value="terraform">Terraform</option><option value="tofu">OpenTofu</option></select>
                  : <select value={st.inventory_id} onFocus={loadInvs} onChange={(e) => invChange(i, e.target.value)} title="Inventory (hosts to target)" style={{ width: 150 }}>
                    {(invs.length === 0 || !st.inventory_id) && <option value="">
                      {invs.length === 0 ? '(no inventory)'
                        : invFromStep(i) ? '(from the Inventory step)' : '(none selected)'}</option>}
                    {invs.map((v) => <option key={v.id} value={v.id}>{v.name}</option>)}
                    <option value="__new">＋ New inventory…</option>
                  </select>}
                <select value={st.credential_id} onChange={(e) => upd(i, { credential_id: e.target.value })} title="SSH / cloud credential" style={{ width: 130 }}>
                  <option value="">(no cred)</option>
                  {creds.map((c) => <option key={c.id} value={c.id}>{c.name}</option>)}
                </select>
              </>)}
          <div className="row" style={{ gap: 2 }}>
            {!isPseudo(st.kind) && <button className={'ghost sm' + (openSteps.has(i) ? ' active' : '')} title="Variables & options" onClick={() => toggleOpts(i)}>Options</button>}
            <button className="ghost sm" title="Move up" onClick={() => move(i, -1)} disabled={i === 0}>↑</button>
            <button className="ghost sm" title="Move down" onClick={() => move(i, 1)} disabled={i === steps.length - 1}>↓</button>
            <button className="danger ghost sm" title="Remove step" onClick={() => del(i)} disabled={steps.length === 1}>✕</button>
          </div>
        </div>
        {openSteps.has(i) && !isPseudo(st.kind) && (
          <div className="pipe-step-opts">
            <Field label={st.kind === 'terraform' ? 'Variables — KEY=value per line (→ -var)'
              : 'Extra vars — KEY=value per line (→ -e)'}>
              <textarea rows={2} value={st.vars} onChange={(e) => upd(i, { vars: e.target.value })}
                placeholder={st.kind === 'terraform' ? 'network=homelab' : 'env=staging'}
                style={{ fontFamily: 'ui-monospace,monospace', fontSize: 12, resize: 'vertical' }} />
            </Field>
            {st.kind === 'ansible' && (
              <div className="row" style={{ gap: 8 }}>
                <Field label="Limit (--limit)"><input value={st.limit} onChange={(e) => upd(i, { limit: e.target.value })} placeholder="web-01, db-*" /></Field>
                <Field label="Start at task"><input value={st.startAt} onChange={(e) => upd(i, { startAt: e.target.value })} placeholder="exact task name" /></Field>
                <Field label="Become (sudo) password"><SecretInput value={st.becomePw} onChange={(e) => upd(i, { becomePw: e.target.value })} placeholder="a password, or secrets.NAME" /></Field>
              </div>
            )}
          </div>
        )}
        </React.Fragment>
      ))}
      </div>
      </div>
      {newInvStep != null && <NameModal title="New inventory" label="Inventory name" placeholder="prod-web"
        onClose={() => setNewInvStep(null)} onSubmit={createInv} />}
      <div className="row" style={{ margin: '8px 0' }}>
        <button className="ghost sm" onClick={add}>＋ Add step</button>
        <div className="spacer" />
        <label className="row" style={{ gap: 6, fontSize: 13, cursor: 'pointer' }}>
          <input type="checkbox" checked={stopOnFail} onChange={(e) => setStopOnFail(e.target.checked)} style={{ width: 'auto' }} />
          Stop on first failure
        </label>
      </div>
      <Field label="Save this sequence as (optional)">
        <input value={name} onChange={(e) => { setName(e.target.value); setErr('') }}
               placeholder="e.g. web-tier full cadence" />
      </Field>
      {savedNote && <div className="muted" style={{ fontSize: 12.5, marginBottom: 8 }}>{savedNote}</div>}
      {node}
      <div className="row">
        {/* Disabled until the sequence has a name, because a saved sequence is found
            by name. The field above it says "(optional)" -- true of RUNNING, not of
            saving -- so the button read as simply broken ("the save button isn't
            working"). A disabled control that does not say what it wants is a dead
            control; both the tooltip and the note beside it now say it. */}
        <button className="ghost" disabled={!name.trim()}
          title={!name.trim()
                   ? 'Type a name in “Save this sequence as” above — a saved sequence is found by its name'
                   : (editId ? 'Overwrite the saved pipeline with what is on screen'
                             : 'Keep this sequence so you never have to build it again')}
          onClick={() => wrap(async () => {
            const body = { project_id: project.id, name: name.trim(), steps: payloadOf(), stop_on_failure: stopOnFail }
            const d = editId
              ? await api(`pipelines/${editId}`, { method: 'PUT', json: body })
              : await api('pipelines', { method: 'POST', json: body })
            const pl = d.pipeline
            setSaved((s) => [pl, ...s.filter((x) => x.id !== pl.id)])
            setEditId(pl.id)
            // Opened from the Pipelines page, saving is the whole errand, so hand back
            // and close. Opened from the IDE there is nowhere to hand back TO -- closing
            // silently would look like nothing happened, so stay put and say so.
            if (onSaved) { onClose(); onSaved(pl) }
            else setSavedNote(`Saved as “${pl.name}” — it will be waiting under “Start from a saved pipeline” next time.`)
          })}>💾 {editId ? 'Update' : 'Save'}</button>
        {!name.trim() && (
          <span className="muted" style={{ fontSize: 12.5 }}>
            ← name it above to save it. Running it needs no name.
          </span>
        )}
        <div className="spacer" />
        <button className="primary" onClick={() => wrap(async () => {
          const d = await api('pipelines/run', { method: 'POST', json: { project_id: project.id, steps: payloadOf(), stop_on_failure: stopOnFail } })
          onClose(); onLaunched(d.run_ids[0])
        })}>Run {steps.length} step{steps.length > 1 ? 's' : ''} in sequence</button>
      </div>
    </Modal>
  )
}
