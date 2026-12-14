# Troubleshooting SLEP

Sysible Linux Engineering Platform. Keyed on what you saw.

See also: [GUIDE.md](GUIDE.md) · [RUNNING.md](RUNNING.md) ·
[platform-wide troubleshooting](https://github.com/sysiblesoftware/sysible-linux-operations-platform/blob/main/docs/TROUBLESHOOTING.md)

---

## Triage

```bash
sysiblectl status slep
sysiblectl logs slep 400
```

In the console, every log and output pane has a copy button — use it rather
than retyping an error.

---

## Runs

### A run shows "Starting…" and has already ended

A run that has ended never renders as "Starting…". If you see it, reload; if it
persists, the run record and the graphic disagree and the run record is
authoritative.

### A Terraform step that failed drew eight green rows

Fixed. A failed step is not drawn as a set of successes. If a step's rows look
better than its outcome, trust the outcome.

### The run graphic cannot say which step the run is on, or a step has no name

Every step is named on the graphic from the moment it exists — it used to gain
its name only after it had run several tasks, so an Ansible step was anonymous
for the part of the run you most wanted to watch.

### A step view crashes with "loose is not defined"

Fixed. A crash in one view costs you that view, not the whole console.

### The run failed on a missing secret, and said so on task ten

A missing vault secret is named in the run **header**, before the run gets that
far.

---

## Secrets

### A field shows `secrets.NAME` starred out

A field that invites `secrets.NAME` must not star it out — it is a reference,
not a password. The VM login password field takes `secrets.NAME` and shows it.

### A password field was given a secret reference and took it literally

Connect refuses a secret **reference** where it wants a password, and SLEP's
admin gate on a host password does not depend on how the secret is spelled. If
a run authenticated with the literal string `secrets.NAME`, you are on a build
before that fix.

### "Variable Vault" is gone

Renamed to **Secrets**. Every existing playbook still runs: the `vault.` prefix
still works.

---

## Hypervisors and provisioning

### "Test this host" goes green on a host Prepare then refuses

Fixed — the readiness check now checks what Prepare actually needs, including
that Ansible can run, not merely that the host answers.

### Preparing a host built the wrong network or pool

Preparing a host must build the network and pool **that host is set to**. A
mismatch between the dialog and what was created is this.

### A VM never got an address

Said once, with the actual reason, rather than five guesses. The cases that look
identical and are not:

- a **bridged network has no DHCP leases** — that is not a VM fault;
- an **empty lease table** is not always a fault;
- a **routed network with no DHCP range** is its own case;
- the real question is whether the guest ever sent a DHCP request at all.

A lease timeout points at the diagnostic built for it. Follow that rather than
guessing.

### A network is defined but inactive

Fixable from SLEP, the way an inactive pool already was.

### Five minutes was not long enough for first boot

It is the only budget on an older build, and a first boot can exceed it —
especially on a cloud image doing its initial `cloud-init`.

### The bootstrap fought cloud-init for the package manager and lost

A known collision. SLEP runs the bootstrap itself now; you do not have to wire
it up.

### A cloud image will not boot on this host

A cloud image is built for **one machine architecture**, and nothing used to
check. An arm64 image on an amd64 hypervisor fails in a way that looks like a
broken image.

### Only some VMs got the host CPU, which looked like "only some distros fail"

A CPU model applied inconsistently across a loop. Not a distro problem.

### Pointing SLEP at our own Server image fails with a riddle

Fixed — it says what is actually wrong with the image.

### libvirt asks for a password, or refers you to polkit

libvirt refers non-root callers to polkit, and a dispatched command has no way
to answer it. SLEP's key is installed for libvirt so this does not arise. Every
host script sends the password with **each** sudo rather than relying on a
cached ticket, which is what broke when a dispatch outlived the ticket.

---

## Projects, inventories and pipelines

### Destroyed VMs are still listed in the Controller

A destroyed VM cannot disenroll itself: `disenroll_agent.sh` runs **on** the
host and signs with the agent secret in its state file, and both went with the
disk. The destroy has to tell the Controller, and it does.

What it removes is what it actually destroyed, read from Terraform state before
and after the run — not the project's whole inventory, and not conditional on
the destroy exiting cleanly. A destroy that tears down six machines of eight and
then fails disenrolls those six; the two survivors keep their records.

If dead hosts are still listed:

- they were destroyed by a build older than this behaviour — remove them from
  the Controller by hand, once;
- or the project has no Controller resolved, or the Controller could not be
  reached. The run log says which, in a line beginning `-- SLEP:`. The destroy
  itself is not failed by this.

Hosts destroyed outside SLEP — `virsh destroy`, or a Terraform run from your own
shell — are not seen by any of this, and stay enrolled. Use a **Decom** step for
those, or remove them in the Controller.

### Decommissioning deliberately: the Decom step

`Decom ← Controller` is a pipeline step. It removes machines from the Controller
and does nothing else — it does not tear anything down.

Connect's host list follows, because Connect mirrors the Controller: its sync
drops hosts the Controller no longer has, on load and about once a minute. So a
decommissioned machine leaves Connect too, a short time later rather than in the
same instant — if you are watching Connect, wait for the next sync before
concluding the step did nothing.

**Name the machines on the step.** That is the point of it: a machine destroyed
outside SLEP was never in this project's inventory, so nothing that reads the
inventory could ever reach it. One name per line, or commas, or spaces.

Leave the box blank and it falls back to the machines this project built, which
is the common case and needs no typing. The run log says which of the two it
used, because "I removed eight machines" should never be a surprise.

Use it when you want the removal to be explicit rather than a side effect of a
destroy: machines destroyed outside SLEP, handing hosts to another team, or
retiring the Controller rather than the hosts.

**Put it before Destroy.** A Decom placed after a successful destroy finds
nothing, because the destroy empties the project's inventory — and has already
disenrolled what it removed, so there is nothing left for the step to do. The
run says so rather than leaving you to work it out.

A Decom that removes nothing is a **success**, not a failure: a pipeline ending
in one must not go red for being run twice.

### A new project's pipeline step targeted another project's inventory

Fixed. If a run touched hosts from a different project, this is it — check the
step's inventory explicitly.

### One project built one VM and the run configured nine, eight of them corpses

Same class: a step addressed a stale inventory. The eight were previously
destroyed VMs still listed.

### Regenerating a spec rebuilt every VM with no password on it

A regeneration must not silently drop credentials. Check any VM built by a
regenerated spec before trusting it.

### A project's Terraform is older than SLEP

A project's Terraform is written once and never updated, and SLEP says so when
the generator stamp is older than the current one. That notice is informational
— it does not mean the project is broken.

### Deleting a Controller and re-adding it left every Enroll step broken

Re-adding a Controller gives it a new identity; steps that referenced the old
one need repointing.

### An Ansible step whose target cannot be a playbook

Refused at launch rather than part-way through the run.

### Running several playbooks in one step

Supported — one Ansible step can run several playbooks without a row each.

### The Python interpreter is wrong on the target

Choose the target Python at the moment you press **Run**, not in the inventory.
It is settable for an ordinary playbook run too.

---

## Access and tenancy

### Projects disappeared, or an organization is missing

SLEP takes organization membership from SLOP when it is behind the gateway. The
contract has three states and they are not the same:

| What the gateway sends | What SLEP does |
|---|---|
| nothing | falls back to SLEP's own teams (standalone, or an older gateway) |
| "none" | honours it — no organizations |
| membership | authoritative |

If a user sees nothing, check whether their SLOP grant is scoped to an
organization SLEP also has: a tenant that exists in SLOP and not in SLEP grants
nothing here. Organizations are matched **by name**.

### Editing a SLEP team changes nothing

Expected behind SLOP. Membership comes from Sysible Administration; the members
and teams panels are a fallback used only when the gateway asserts nothing. The
console says which authority is in force.

### An expired SLOP session rendered as a parse error

An expired session is not an API response, and is no longer parsed as one.

---

## Connecting to the Controller

### A typo in the Controller URL was reported as a DNS failure

A mistyped address is named as a typo. A missing colon in the URL is reported as
a missing colon, not as DNS.

### Pointing SLEP at the platform's front door fails on TLS

Say so rather than failing on TLS: SLEP wants the Controller, not the gateway.

### "The agent does not register"

Ask the host, not the operator. See the Controller guide's certificate section —
`sysiblectl certs` first.

---

## What to attach

```bash
sysiblectl status slep  > status.txt 2>&1
sysiblectl logs slep 500 > logs.txt 2>&1
```

Plus the run id, and the step that failed. SLEP says which build **and which
instance** it is — include that line.
