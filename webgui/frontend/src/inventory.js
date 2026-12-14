// Choosing an inventory, as a rule rather than as a habit.
//
// Deliberately free of browser globals -- api.js reads `import.meta.env` at
// module scope, so importing this from there cannot be executed outside a
// bundler and the rule could only ever be checked by grepping the source. The
// bug this fixes was invisible to a grep: every call site LOOKED reasonable.
//
// Which inventory a step or run should PRE-SELECT, given everything
// `GET /inventories` returned (it is deliberately unscoped — you may target
// another project's hosts on purpose) and the project being worked in.
//
// Answers only with an inventory BELONGING TO THAT PROJECT, or with '' meaning
// nothing is selected. It used to be `list[0]`: the first inventory on the whole
// installation, sorted by name. A brand-new project's Ansible step silently
// adopted a stranger's inventory, the pipeline's auto-Inventory step saw a
// downstream step naming one and honoured it, and a fresh VM was written in
// beside eight machines from a lab that no longer existed — 8/9 of the run
// failed, every failure a corpse.
//
// '' is a real answer, not a fallback for "could not decide": a pipeline's
// Inventory step creates this project's inventory and points the later steps at
// it, so an empty value resolves correctly where a guess does not.
export function defaultInventoryId(list, projectId) {
  const own = (list || []).find((v) => v && v.project_id === projectId)
  return own ? String(own.id) : ''
}
