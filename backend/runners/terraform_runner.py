"""Terraform / OpenTofu runner — run `<tool> <action>` against a project's .tf.

The run's `target` is the action: `plan`, `apply`, or `destroy`. State lives in
the project workdir (terraform.tfstate), so plan/apply/destroy over the same
project share state the way a normal checkout does. Provider credentials come
from an attached 'cloud' credential whose secret is KEY=VALUE env lines (e.g.
AWS_ACCESS_KEY_ID=…), injected into the run environment. extra_vars become
`-var key=value`.

The CLI can be Terraform (`terraform`) or OpenTofu (`tofu`) — OpenTofu is a
drop-in, CLI-compatible fork, so the same project runs under either. The tool is
chosen per run (stash_tool), or via the SLEP_TF_TOOL env, else auto-detected.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

from .. import db, keydist
from . import _common

ACTIONS = {"plan", "apply", "destroy"}

# Transient per-run tool choice ('terraform' | 'tofu'), set just before launch()
# and consumed once inside it. Same-process dict, mirrors the Ansible runner.
_TOOL: dict[int, str] = {}


def stash_tool(run_id: int, tool: str) -> None:
    tool = (tool or "").strip().lower()
    if tool:
        _TOOL[run_id] = tool


def pop_tool(run_id: int) -> str:
    return _TOOL.pop(run_id, "")


# Provider/lock mismatch signatures. When a stale .terraform.lock.hcl pins a
# provider version whose schema no longer matches the config, every argument
# reads as "Unsupported argument" / "Missing required argument". Re-initialising
# with -upgrade re-resolves the lock to the config's version constraints.
_SCHEMA_MISMATCH = (
    "Unsupported argument",
    "Missing required argument",
    "but no definition was found",
    "does not match configured",
    "no suitable version",
    "Failed to query available provider packages",
)

# A libvirt_domain whose STATE was written with qemu_agent=true (an earlier SLEP
# release) can't be REFRESHED when the guest agent isn't connected — plan/refresh
# dies here before it can apply the change that removes qemu_agent. Detected so the
# apply/destroy can be retried with -refresh=false (see self-heal tier 4).
_AGENT_REFRESH_ERR = (
    "Guest agent is not responding",
    "error retrieving interface addresses",
)


# The dmacvicar provider's lease timeout. Its own message is five numbered
# questions -- domain running? interface addressed? libvirt networking? DHCP on
# this network? guest agent for bridge mode? -- and every one of them is about
# networking. The answer frequently is not. The generated domain's serial console
# is a pty and a pty is not retained, but /var/log/libvirt/qemu/<name>.log keeps
# qemu's own stderr for every started domain, and that is where a real cause such
# as "Could not open ...qcow2: Permission denied" sits while the operator is being
# sent to look at DHCP.
#
# SLEP already has a read-only diagnostic that reads exactly that (hypervisor.
# WHY_NO_IP_SH, surfaced as "Why did a VM get no IP?"), and the run log said
# nothing about it -- so the operator got the five questions and no hint that the
# answer was one click away.
_NO_IP_ERR = ("couldn't retrieve IP address of domain",)

# Terraform's own default. Named so the apply's choice reads as a choice.
_TF_DEFAULT_PARALLELISM = 10

# The SDK's own words when a create runs out of clock. libvirt_volume declares no
# Timeouts block in the provider (checked against v0.7.6), so it gets the
# helper/schema default of 20 minutes and NOTHING in the .tf can raise it.
_VOLUME_DEADLINE_ERR = ("context deadline exceeded",)


def _deadline_guidance(project_id: int, log_path) -> list[str]:
    """What "context deadline exceeded" on a libvirt_volume actually means.

    On its own it is a Go error with no subject, no limit and no advice, and it
    reads like the hypervisor hung. It means one thing: a volume create used up
    the provider's fixed 20 minutes. Say which volume, what it was fetching, and
    that the clock is not configurable — the operator cannot find any of that out
    from the message, and the obvious reading (the image URL is dead) is wrong
    when the download never got a chance to start."""
    import re  # module convention: local, like every other regex helper here
    try:
        text = log_path.read_text()
    except OSError:
        return []
    vols = []
    for m in re.finditer(r"^\s+with\s+(libvirt_volume\.[A-Za-z0-9_\[\]\".-]+?),\s*$",
                         text, re.M):
        if m.group(1) not in vols:
            vols.append(m.group(1))
    if not vols:
        return []
    out = ["\n-- 'context deadline exceeded' here is the libvirt provider's own 20-minute",
           "-- limit on creating a volume. It is fixed: the provider declares no timeouts",
           "-- block on libvirt_volume, so no setting in main.tf can raise it."]
    for addr in vols:
        src = _volume_source(project_id, addr)
        out.append(f"--   {addr} ran out of that time" + (f" fetching {src}" if src else ""))
    out += [
        "-- The clock starts when terraform BEGINS the resource, not when it gets to",
        "-- work: the provider holds one lock per storage pool across every volume and",
        "-- cloud-init image, so anything queued behind a slow download spends its own",
        "-- budget waiting. SLEP now applies one resource at a time (-parallelism=1) so",
        "-- each image gets the full 20 minutes to itself.",
        "-- If an image genuinely needs longer than 20 minutes on this link, that is the",
        "-- remaining case: fetch it to the pool once, by hand, and point the group at",
        "-- the local file instead of the URL.",
    ]
    return out


def _volume_source(project_id: int, addr: str) -> str:
    """The `source = "..."` of a volume resource, read out of the project's main.tf,
    so the operator is told WHAT was downloading rather than just which address."""
    import re
    try:
        name = addr.split(".", 1)[1].split("[")[0]
        text = (db.project_dir(project_id) / "main.tf").read_text()
        blk = re.search(r'resource\s+"libvirt_volume"\s+"' + re.escape(name) + r'"\s*\{(.*?)\n\}',
                        text, re.S)
        if not blk:
            return ""
        m = re.search(r'^\s*source\s*=\s*"([^"]+)"', blk.group(1), re.M)
        return m.group(1) if m else ""
    except Exception:  # noqa: BLE001
        return ""



def _no_ip_already_excluded(project_id: int) -> list[str]:
    """Causes of the lease timeout this project's OWN Terraform already rules out.

    Worth saying, because each one sends the operator somewhere different and two
    of the three are invisible in the error. Read from main.tf rather than assumed
    from the generator stamp: a hand-edited file is still the file that ran.
    """
    import re
    try:
        text = (db.project_dir(project_id) / "main.tf").read_text()
    except OSError:
        return []
    out = []
    # PER DOMAIN, not per file. `"host-passthrough" in text` reads the whole
    # main.tf, and in groups mode that file holds one resource per group --
    # vm_arch, vm_suse, vm_ubuntu. One domain carrying the CPU was enough to
    # print "the VMs are given the host CPU" as a cause RULED OUT while the
    # domain that actually failed had no cpu block at all.
    #
    # That is not hypothetical. The migration guard had the identical bug and was
    # fixed; this copy of the same question was left reading the whole file. The
    # symptom it hides is exact: Rocky/Alma 9+, Arch and openSUSE abort in glibc
    # on the emulated QEMU v1 CPU before networking starts, so the provider waits
    # for a lease that is never coming and reports a DHCP problem -- while Debian
    # and Ubuntu boot on v1 and look perfectly healthy beside them. "Only one
    # died", and it is the arch one, is what that looks like from outside.
    if _domains_without_host_cpu(text) == []:
        if "host-passthrough" in text:
            out.append("every VM is given the host CPU, so this is not the glibc abort at "
                       "boot that hits Rocky/Alma 9+, Arch and openSUSE on an emulated CPU")
    return out


def _domains_without_host_cpu(text: str) -> list[str]:
    """The libvirt_domain resources with no `cpu {` block of their own.

    Returns names, so the caller can say WHICH -- when some domains have it and
    others do not, which one failed is the entire question.
    """
    import re
    missing = []
    for blk in re.split(r'(?=resource "libvirt_domain")', text):
        if not blk.startswith('resource "libvirt_domain"'):
            continue
        m = re.match(r'resource "libvirt_domain" "([^"]+)"', blk)
        if re.search(r'^\s*cpu\s*\{', blk, re.M):
            continue
        missing.append(m.group(1) if m else "a VM")
    return missing


def _no_ip_worth_checking(project_id: int) -> list[str]:
    """Causes this project's Terraform makes LIKELY -- the opposite list.

    The absence of `qemu_agent = true` used to be printed as a cause RULED OUT:
    "no VM forces address detection through the QEMU guest agent, so the DHCP
    lease is being read the way it should be". That is an assumption dressed as
    an exclusion, and on one kind of network it names the actual cause.

    libvirt runs dnsmasq only for a network it ROUTES (nat/route/isolated). For
    <forward mode='bridge'/> the VMs sit on the host LAN, the LAN's DHCP server
    answers them, and libvirt's lease table stays empty forever -- for a
    completely healthy VM with a completely good address. wait_for_lease can then
    never return, which is this exact timeout, and the only way to read the
    address is the guest agent, which this project is not asking for.

    So it is a candidate, named with the one command that settles it, and never
    asserted: whether the network is bridged is a fact about the HOST, which this
    function cannot see. "Why did a VM get no IP?" now reads it directly.
    """
    import re
    try:
        text = (db.project_dir(project_id) / "main.tf").read_text()
    except OSError:
        return []
    if re.search(r"\n[ \t]*qemu_agent[ \t]*=[ \t]*true", text):
        return []           # the project already reads the address from the agent
    if not re.search(r"wait_for_lease[ \t]*=[ \t]*true", text):
        return []           # not waiting on a lease at all; this does not apply
    out = []
    # THE CHEAPEST QUESTION, AND THE ONE NOBODY ASKS. A VM that was still booting
    # when the provider's wait expired is INDISTINGUISHABLE, in this error, from a
    # VM that failed -- and the remedy is the opposite of debugging the guest.
    #
    # Reported twice from one host. First time, one of two Arch VMs had no
    # address; the lease table showed its twin at 192.168.100.90 and five others
    # fine. Second time both Arch VMs timed out at 4m50s against a five-minute
    # wait, while ubuntu, suse and rocky succeeded. Their qemu logs were clean,
    # both domains were running, both had their cloud-init ISO attached, and
    # -cpu host confirmed the CPU was passed through. Nothing had failed. They
    # were slow -- eight VMs with one vCPU each, booting at once, on the image
    # that does the most work on first boot.
    #
    # It is first because it costs one command and settles the whole question.
    out.append("check whether the VM has an address NOW: virsh -c qemu:///system "
               "net-dhcp-leases <network>. If it does, nothing failed -- the guest "
               "was still booting when the provider's wait ran out, and what you "
               "are looking at is a timeout, not a fault.")
    out.append("that is likeliest when several VMs boot at once with one vCPU "
               "each, and on whichever image does the most work on first boot; "
               "'Still creating... [4m50s elapsed]' against a five-minute wait is "
               "the shape of it.")
    # The one that has bitten this project twice. If it applies, it goes FIRST:
    # it explains a single VM failing out of several, which no network cause does.
    no_cpu = _domains_without_host_cpu(text)
    if no_cpu and "host-passthrough" in text:
        # Ahead of the timeout note: a domain with no CPU block does not boot at
        # all, so no amount of waiting would have helped it.
        out.insert(0, f"these VMs have NO cpu block while others in this file do: "
                   f"{', '.join(no_cpu)}. On the default emulated QEMU CPU (x86-64-v1) "
                   f"Rocky/Alma 9+, Arch and openSUSE abort in glibc before networking "
                   f"starts -- so they never ask for an address and the provider reports "
                   f"it as DHCP. Debian and Ubuntu boot on v1 and look fine beside them.")
        out.insert(1, "the fix is cpu { mode = \"host-passthrough\" } on each of those "
                      "resources; re-generating the project adds it to every domain.")
        # NOT a way to rule it out. The glibc abort prints on the guest CONSOLE,
        # which this generator makes a pty and does not retain -- so an empty
        # grep here means nothing was captured, not that nothing happened.
        # `virsh dumpxml <vm> | grep -A2 "<cpu"` is the check that settles it,
        # and -cpu host in the qemu command line is the same answer.
        out.insert(2, "confirm from the domain itself, not from a log: virsh "
                      "dumpxml <vm> | grep -A2 '<cpu' -- or -cpu host in its qemu "
                      "command line. The abort prints on the guest console, which "
                      "is a pty here and is not retained, so grepping qemu's "
                      "stderr for it proves nothing either way.")
    net = ""
    try:
        v = (db.project_dir(project_id) / "variables.tf").read_text()
        m = re.search(r'variable\s+"network"\s*\{[^}]*?default\s*=\s*"([^"]+)"', v, re.S)
        net = m.group(1) if m else ""
    except OSError:
        pass
    named = f" '{net}'" if net else ""
    return out + [
        f"this project waits for a libvirt DHCP lease, so it assumes the network{named} "
        f"is one libvirt routes (nat/route/isolated).",
        f"if that network is BRIDGED, libvirt runs no DHCP on it and there is no lease "
        f"table to appear in -- the wait can never succeed, however healthy the VM is.",
        f"on the hypervisor: virsh net-dumpxml{' ' + net if net else ' <network>'} "
        f"| grep -i forward",
        f"if it says mode='bridge', set this project's network mode to 'bridge' in Build "
        f"infrastructure -- the VM then carries qemu_agent = true and the address is read "
        f"from the guest agent instead.",
    ]


def _no_ip_guidance(project_id: int) -> list[str]:
    """Run-log lines pointing at the diagnostic built for this exact failure."""
    lines = [
        "",
        "-- SLEP: a VM was created and started but never appeared in the DHCP lease table,",
        "--   so the provider gave up waiting for its address. The five suggestions above",
        "--   are all about networking, and the cause often is not: the generated domain's",
        "--   console is a pty and is not retained, but qemu's own stderr is kept for every",
        "--   started VM in /var/log/libvirt/qemu/<name>.log, and the provider never reads it.",
        "--",
        "--   Hypervisors → Manage → “Why did a VM get no IP?” reads each VM's state, its",
        "--   DHCP lease, that qemu log and any AppArmor/SELinux denial, and says which one",
        "--   explains it. It changes nothing. For the commonest cause — a VM that cannot",
        "--   open its own disk — “Check storage permissions” reports it (read-only) and",
        "--   “Fix permissions” repairs it.",
    ]
    check = _no_ip_worth_checking(project_id)
    if check:
        lines.append("--")
        lines.append("--   Worth checking FIRST, from this project's own Terraform:")
        lines += [f"--     • {c}" for c in check]
    ruled = _no_ip_already_excluded(project_id)
    if ruled:
        lines.append("--")
        lines.append("--   Already ruled out by this project's own Terraform:")
        lines += [f"--     • {r}" for r in ruled]
    return lines


def _orphan_cloudinit_isos(log_path) -> list[str]:
    """Volume names from any 'storage volume '<name>' exists already' errors in the
    run log — the cloud-init ISOs a partial apply orphaned. De-duplicated, ISOs only
    (so we never touch a real disk even if the message shape changes)."""
    import re
    try:
        text = log_path.read_text()[-12000:]
    except OSError:
        return []
    names = re.findall(r"storage volume '([^']+)' exists already", text)
    seen, out = set(), []
    for n in names:
        if n.endswith("-ci.iso") and n not in seen:
            seen.add(n)
            out.append(n)
    return out


def _delete_libvirt_volumes(project_id: int, names: list[str], emit) -> bool:
    """virsh vol-delete the named volumes from the project's libvirt pool. Best-
    effort: returns True if at least one delete succeeded (so a retry is worth it).
    Uses the project's own connection URI and configured pool."""
    import re
    import shutil
    if not shutil.which("virsh"):
        emit("-- can't auto-clean: `virsh` isn't installed on the SLEP host. Delete the "
             "volume(s) on the hypervisor: " + ", ".join(f"virsh vol-delete {n} --pool <pool>" for n in names))
        return False
    uri = _libvirt_uri_for(project_id)
    if not uri:
        return False
    # Pool the cloud-init disk lands in: the project's configured pool (default).
    pool = "default"
    try:
        vf = db.project_dir(project_id) / "variables.tf"
        m = re.search(r'variable\s+"pool".*?default\s*=\s*"([^"]+)"', vf.read_text(), re.S)
        if m:
            pool = m.group(1)
    except OSError:
        pass
    any_ok = False
    for n in names:
        try:
            p = _run_quiet(["virsh", "-c", keydist.libvirt_uri(uri), "vol-delete", n, "--pool", pool])
            if p == 0 or _run_quiet(["virsh", "-c", keydist.libvirt_uri(uri), "vol-delete", n]) == 0:
                any_ok = True
                emit(f"-- removed stale volume '{n}'.")
        except Exception:  # noqa: BLE001
            pass
    return any_ok


def _tf_var_default(project_id: int, name: str, fallback: str = "") -> str:
    """Read a variable's `default` from the project's variables.tf (string or number).
    Cheap regex — the file is SLEP-generated, so the shape is known."""
    import re
    try:
        t = (db.project_dir(project_id) / "variables.tf").read_text()
    except OSError:
        return fallback
    m = re.search(r'variable\s+"' + re.escape(name) + r'"\s*\{.*?default\s*=\s*"?([^"\n}]+?)"?\s*\n', t, re.S)
    return m.group(1).strip() if m else fallback


def _project_name_slugs(project_id: int) -> list[str]:
    """Every name prefix THIS project's VMs are built under.

    It used to ask only for the `name_prefix` terraform variable, defaulting to
    "app". A MULTI-GROUP project declares no such variable -- its groups are named
    independently ("rocky-lab", "suse-lab") -- so the default stood, every regex
    below looked for "app-*", and the sweep has matched nothing at all for every
    multi-group project since they were added. It ran, found nothing, reported
    nothing, and the orphans it exists to remove stayed on the hypervisor.

    Read the slugs out of the generated main.tf, which is where they actually are,
    and keep name_prefix for the single-group config that does declare it."""
    import re
    out = []
    try:
        text = (db.project_dir(project_id) / "main.tf").read_text()
    except OSError:
        text = ""
    # A group's base image is `name = "<slug>-base.qcow2"`; a group with no base
    # image of its own still names its disks `name = "<slug>-${count.index + 1}"`.
    for m in re.finditer(r'name\s+=\s+"([A-Za-z0-9][A-Za-z0-9_-]*)-base\.qcow2"', text):
        out.append(m.group(1))
    for m in re.finditer(r'name\s+=\s+"([A-Za-z0-9][A-Za-z0-9_-]*)-\$\{count\.index', text):
        out.append(m.group(1))
    pref = _tf_var_default(project_id, "name_prefix", "")
    if pref:
        out.append(pref)
    seen, uniq = set(), []
    for x in out:
        if x not in seen:
            seen.add(x)
            uniq.append(x)
    return uniq or ([_tf_var_default(project_id, "name_prefix", "app")] if not uniq else uniq)


def _base_volume_files(project_id: int) -> dict:
    """{terraform resource name -> the file it creates in the pool}, read out of
    main.tf: `resource "libvirt_volume" "base_rocky_lab" { name = "rocky-lab-base.qcow2" }`.

    Parsed as a PAIR rather than derived by turning underscores into hyphens: the
    resource name and the volume name come from two different slug functions, and
    a rule that happens to hold for "rocky lab" is a guess for the next group
    somebody names."""
    import re
    try:
        text = (db.project_dir(project_id) / "main.tf").read_text()
    except OSError:
        return {}
    out = {}
    for m in re.finditer(r'resource\s+"libvirt_volume"\s+"(base_[A-Za-z0-9_]+)"\s*\{(.*?)\n\}',
                         text, re.S):
        nm = re.search(r'^\s*name\s*=\s*"([^"]+)"', m.group(2), re.M)
        if nm:
            out[m.group(1)] = nm.group(1)
    return out


def _kept_base_volumes(project_id: int) -> set[str]:
    """Base image FILES this project means to keep: the ones terraform has in state.

    The sweep has to tell a kept image from a wrecked one. A base volume terraform
    holds in state is one it finished building -- the image a destroy now leaves
    behind on purpose so the next apply clones it instead of re-downloading. A
    base volume sitting in the pool that terraform does NOT have is the opposite:
    the leftover of a create that failed partway, which is exactly what a fixed
    20-minute deadline on a 1 GB download produces. Keeping that would have every
    future VM clone a truncated image, so it is swept like any other orphan.

    An unreadable state keeps everything the config declares: a sweep that cannot
    tell removes nothing rather than removing something good."""
    files = _base_volume_files(project_id)
    res = _state_resources(project_id)
    if res is None:
        return set(files.values())
    have = {r["name"] for r in res if _is_base_volume(r) and r["count"]}
    return {f for rname, f in files.items() if rname in have}


def _deep_destroy_libvirt(project_id: int, emit) -> int:
    """After a libvirt `destroy`, sweep the hypervisor for THIS project's leftover
    objects that terraform state didn't track (a partial earlier apply, cloud-init
    ISOs, a base image whose download died partway) and remove them, so the next
    apply neither collides nor clones something broken.

    A base image terraform HAS in state is deliberately left alone: it is the one
    part of a build that costs ~1-2 GB over the wire and never changes between
    runs. Scoped strictly to this project's own name slugs + pool, so it never
    touches another project's VMs.
    virsh-only (the orphan-on-destroy behaviour is the libvirt provider's); returns
    the count removed."""
    import re
    import shutil
    uri = _libvirt_uri_for(project_id)
    if not uri or not shutil.which("virsh"):
        return 0
    slugs = _project_name_slugs(project_id)
    pool = _tf_var_default(project_id, "pool", "default")
    if not slugs:
        return 0
    keep = _kept_base_volumes(project_id)
    removed = 0

    # A FAILED LISTING IS NOT AN EMPTY HYPERVISOR. Both listings below used to read
    # r.stdout without ever looking at r.returncode, so virsh refusing -- a bad URI,
    # no permission on the socket, libvirtd down -- produced [], which is exactly
    # what "nothing left to sweep" produces. The sweep then removed nothing, emitted
    # nothing and returned 0, while the docstring above promises a clean slate. The
    # next apply walks into the "domain already exists" collision this function
    # exists to prevent and _orphan_domains below exists to parse -- with nothing in
    # the log to say the sweep never ran. So say it.
    def _names(listsub, *extra):
        try:
            r = subprocess.run(["virsh", "-c", keydist.libvirt_uri(uri), "--readonly",
                                listsub, *extra, "--name"],
                               capture_output=True, text=True, timeout=25,
                               env=dict(os.environ))
        except Exception as e:  # noqa: BLE001
            emit(f"-- SLEP: could not ask the hypervisor for `virsh {listsub}` ({e}) — "
                 f"leftover objects were NOT swept, so the next apply may collide.")
            return []
        if r.returncode != 0:
            why = (r.stderr or r.stdout or "").strip().splitlines()
            emit(f"-- SLEP: could not ask the hypervisor for `virsh {listsub}` — leftover "
                 f"objects were NOT swept, so the next apply may collide."
                 + (f" {why[0][:160]}" if why else ""))
            return []
        return [x.strip() for x in r.stdout.splitlines() if x.strip()]

    # Domains named "<prefix>-<n>" — destroy (power off) then undefine (disks stay,
    # they're swept separately below). List all and match this project's pattern.
    alt = "|".join(re.escape(s) for s in slugs)
    doms = _names("list", "--all")
    dom_re = re.compile(r'^(?:' + alt + r')-\d+$')
    stale_doms = [d for d in doms if dom_re.match(d)]
    if stale_doms and _delete_libvirt_domains(project_id, stale_doms, emit):
        removed += len(stale_doms)
    # Volumes: "<slug>-base.qcow2", "<slug>-<n>.qcow2", "<slug>-<n>-ci.iso".
    vols = _names("vol-list", pool)
    vol_re = re.compile(r'^(?:' + alt + r')-(base\.qcow2|\d+\.qcow2|\d+-ci\.iso)$')
    stale_vols = [v for v in vols if vol_re.match(v)]
    # A BASE IMAGE TERRAFORM HAS IN STATE IS DELIBERATELY KEPT, so a destroy stops
    # throwing away the one expensive thing and the next apply clones it. One that
    # is NOT in state is the leftover of a create that failed partway -- a
    # truncated download -- and every VM cloning it would inherit the damage.
    orphan_bases = [v for v in stale_vols if v.endswith("-base.qcow2") and v not in keep]
    stale_vols = [v for v in stale_vols
                  if not v.endswith("-base.qcow2") or v in orphan_bases]
    if orphan_bases:
        emit(f"-- SLEP: {len(orphan_bases)} base image(s) are on the hypervisor but not in "
             f"terraform's state — leftovers of a create that did not finish, so they are "
             f"removed rather than cloned: {', '.join(orphan_bases)}.")
    if keep:
        emit(f"-- SLEP: keeping {len(keep)} built base image(s) — the next apply clones them "
             f"instead of downloading again: {', '.join(sorted(keep))}.")
    if stale_vols and _delete_libvirt_volumes(project_id, stale_vols, emit):
        removed += len(stale_vols)
    if removed:
        emit(f"-- SLEP: swept {removed} leftover libvirt object(s) for "
             + ", ".join(f"“{s}-*”" for s in slugs) + ".")
    return removed


def _orphan_domains(log_path) -> list[str]:
    """Domain (VM) names from any 'domain '<name>' already exists' errors in the run
    log — VMs a partial apply defined on the hypervisor but didn't record in state,
    so the next apply collides. De-duplicated."""
    import re
    try:
        text = log_path.read_text()[-12000:]
    except OSError:
        return []
    seen, out = set(), []
    for n in re.findall(r"domain '([^']+)' already exists", text):
        if n not in seen:
            seen.add(n)
            out.append(n)
    return out


def _delete_libvirt_domains(project_id: int, names: list[str], emit) -> bool:
    """Destroy + undefine orphaned libvirt domains so a re-apply can recreate them.
    Storage is deliberately NOT removed (the disk volumes are managed by the config
    and are cleaned separately when stale) — only the domain definition goes. Best-
    effort; returns True if at least one was removed."""
    import shutil
    if not shutil.which("virsh"):
        emit("-- can't auto-clean: `virsh` isn't installed on the SLEP host. Remove the "
             "domain(s) on the hypervisor: "
             + "; ".join(f"virsh destroy {n} ; virsh undefine {n} --nvram" for n in names))
        return False
    uri = _libvirt_uri_for(project_id)
    if not uri:
        return False
    any_ok = False
    for n in names:
        _run_quiet(["virsh", "-c", keydist.libvirt_uri(uri), "destroy", n])   # power off if running (ok to fail)
        # Cover UEFI nvram + managed-save + snapshot metadata, falling back to a
        # plain undefine. NEVER --remove-all-storage — the disks must survive.
        rc = _run_quiet(["virsh", "-c", keydist.libvirt_uri(uri), "undefine", n, "--nvram",
                         "--managed-save", "--snapshots-metadata"])
        if rc != 0:
            rc = _run_quiet(["virsh", "-c", keydist.libvirt_uri(uri), "undefine", n])
        if rc == 0:
            any_ok = True
            emit(f"-- removed stale domain '{n}' (its disk volumes were left intact).")
    return any_ok


def _state_resources(project_id: int) -> list[dict] | None:
    """Every resource in terraform's state as {type, name, count}, or None if the
    state is there and could not be read.

    Read from terraform.tfstate directly rather than shelling out to `terraform
    state list`: no binary to find, no 25-second timeout, same under test as in
    production.

    THREE OUTCOMES, which callers must keep apart:
      []    no state written, or state holding nothing -- nothing exists.
      [...] these resources exist.
      None  there IS a state file and it could not be read -- NOTHING IS KNOWN.

    None is not []. Acting on None is run #175's mistake wearing a different coat:
    treating an absence of evidence as evidence of absence."""
    try:
        state = db.project_dir(project_id) / "terraform.tfstate"
    except Exception:  # noqa: BLE001 -- a helper here never fails the run
        return None
    if not state.exists():
        # terraform writes state the moment it creates anything, so no file means
        # nothing was ever built (a failure at init or plan).
        return []
    try:
        data = json.loads(state.read_text() or "{}")
    except (OSError, ValueError):
        return None
    # `module` is the address prefix for a resource declared inside a module
    # ("module.net"). SLEP's generated config has none, but the IDE lets the
    # operator edit main.tf, and a reader that drops them would hand
    # _destroy_targets a list that silently misses whole resources -- they would
    # survive a destroy that reported success.
    out = []
    for r in (data.get("resources") or []):
        if r.get("mode") == "data":
            continue
        mod = str(r.get("module") or "").strip()
        out.append({"type": r.get("type") or "", "name": r.get("name") or "",
                    "module": mod, "count": len(r.get("instances") or [])})
    return out


def _domains_in_state(project_id: int) -> list[str] | None:
    """The libvirt domains in state, by resource address. None if unreadable --
    see _state_resources for why that is not the same as none."""
    res = _state_resources(project_id)
    if res is None:
        return None
    return [(r["module"] + "." if r.get("module") else "") + f"libvirt_domain.{r['name']}[{i}]"
            for r in res if r["type"] == "libvirt_domain"
            for i in range(r["count"])]


def _domain_names_in_state(project_id: int) -> list[str] | None:
    """The NAME of every libvirt domain in state -- what the machine calls
    itself, and what the Controller enrolled it as -- or None when there is a
    state file and it could not be read.

    _domains_in_state answers with resource ADDRESSES, which is what targeting a
    destroy needs. Disenrolling needs the other thing.

    An instance whose attributes carry no name is skipped rather than guessed
    at. It is then missing from the before AND the after set, so it never
    appears in the difference between them, and a clean destroy still catches it
    through the inventory fallback.
    """
    try:
        state = db.project_dir(project_id) / "terraform.tfstate"
    except Exception:  # noqa: BLE001 -- a helper here never fails the run
        return None
    if not state.exists():
        return []
    try:
        data = json.loads(state.read_text() or "{}")
    except (OSError, ValueError):
        return None
    names = []
    for r in (data.get("resources") or []):
        if r.get("mode") == "data" or r.get("type") != "libvirt_domain":
            continue
        for inst in (r.get("instances") or []):
            nm = str(((inst.get("attributes") or {}).get("name")) or "").strip()
            if nm:
                names.append(nm)
    return names


def _casualties(before, after, rc: int, inventory) -> list[str]:
    """The machines a destroy removed, by name.

    `before` and `after` are _domain_names_in_state readings taken around the
    destroy; either is None when the state could not be read.

    Terraform removes a resource from state as it destroys it, one at a time,
    whatever happens afterwards -- so when both readings are good, the
    difference is a FACT about what went, and the exit code is not consulted.
    That is the point: a destroy that tore down six of eight machines and then
    failed used to disenrol none of them.

    With no usable state reading there is nothing to diff, and the old rule is
    the best available: on a clean exit everything this project built is gone,
    and on a failure we do not know, so we touch nothing. Guessing in the other
    direction would disenrol a live fleet.
    """
    if before is not None and after is not None:
        return sorted(set(before) - set(after))
    return [n for n in (inventory or []) if n] if rc == 0 else []


def _is_base_volume(res: dict) -> bool:
    """A shared base image: the downloaded qcow2 every VM in a group clones from.
    infra.py names these resources base_<group slug>, one per group."""
    return res.get("type") == "libvirt_volume" and str(res.get("name", "")).startswith("base_")


def _destroy_targets(project_id: int) -> list[str] | None:
    """The resource addresses a destroy should remove -- everything EXCEPT the
    shared base images -- or None to destroy the lot in the usual way.

    WHY A DESTROY KEEPS THE BASE IMAGES. The saved pipeline is destroy -> apply,
    so a plain destroy threw away four downloaded base images and the apply then
    re-fetched ~4 GB from four mirrors, every run. The libvirt provider holds one
    mutex per storage pool for the whole of a create and libvirt_volume gets the
    SDK's fixed, unraisable 20-minute deadline counted from when terraform STARTS
    the resource -- so those four downloads queue up and whichever is last runs
    out of clock. Run #175: 4m15s, 13m5s, 18m0s, then "context deadline exceeded".
    The images are the one part of the build that never changes between runs.

    Targeting by resource address, NOT by instance, so this is three targets per
    group whether the group builds two VMs or two hundred: `-target=X` covers
    every instance of X. A base image is upstream of its disks (base_volume_id),
    and terraform does not destroy a target's dependencies, so leaving it off the
    list keeps it in state and on the hypervisor.

    None means "no targets, destroy normally": an unreadable state, or a project
    with no base images at all, where the old behaviour is still right."""
    res = _state_resources(project_id)
    if res is None:
        return None
    if not any(_is_base_volume(r) for r in res):
        return None
    out = [(r["module"] + "." if r.get("module") else "") + f"{r['type']}.{r['name']}"
           for r in res if not _is_base_volume(r) and r["count"]]
    # Nothing but base images left. Destroying "everything else" is nothing, and a
    # plain destroy here would take the images -- so say so and target nothing.
    return out


def _pending_base_downloads(project_id: int) -> list[str]:
    """Base images main.tf declares that state does not have yet -- i.e. images
    THIS apply will have to download. Empty once they are built and kept."""
    import re
    try:
        text = (db.project_dir(project_id) / "main.tf").read_text()
    except OSError:
        return []
    declared = re.findall(r'resource\s+"libvirt_volume"\s+"(base_[A-Za-z0-9_]+)"', text)
    if not declared:
        return []
    res = _state_resources(project_id)
    if res is None:
        return declared  # unknown: assume the slow path, which is the safe one
    have = {r["name"] for r in res if _is_base_volume(r) and r["count"]}
    return [d for d in declared if d not in have]


def _apply_parallelism(project_id: int, emit=None) -> int:
    """How many resources this apply may start at once.

    ONE while a base image still has to be downloaded, and terraform's default
    otherwise. Not a performance dial -- a deadline one. Every volume and
    cloud-init ISO in a pool is serialized by the provider's pool mutex whatever
    terraform does, but each one's fixed 20-minute SDK deadline starts when
    terraform INVOKES it, so anything started alongside a slow download spends
    its own budget queueing. That is what killed run #175.

    It must NOT stay at one. 1 is right for the handful of resources an image
    download blocks; it is ruinous for the rest, because domains do not take the
    pool lock and each waits ~35s for its DHCP lease -- a hundred of them is an
    hour in series and six minutes ten at a time. Once the images are in state and
    kept there, nothing in the apply is slow enough to eat anyone else's clock."""
    pending = _pending_base_downloads(project_id)
    if not pending:
        return _TF_DEFAULT_PARALLELISM
    if emit:
        emit(f"-- SLEP: {len(pending)} base image(s) still to download "
             f"({', '.join(p[5:].replace('_', '-') for p in pending)}), so this apply runs one "
             f"resource at a time —")
        emit("-- the provider shares one lock per storage pool and each create has a fixed "
             "20-minute deadline that starts whether or not it has the lock, so starting ten "
             "at once makes nine of them queue on their own clock. Later runs reuse the "
             "images and go back to full speed.")
    return 1

def _cleanup_empty_infra_inventory(project_id: int, emit) -> bool:
    """After a FAILED Create-Infrastructure apply, delete this project's inventory if
    the provision created NOTHING — so retrying doesn't pile up empty "double"
    inventories. Returns True if it deleted one.

    IT MUST ASK THE STATE FIRST. An empty inventory does not mean no VM came up:
    the inventory is filled by the "Build inventory from VMs" step, and that step
    is CANCELED when the apply fails, so a partial apply ALWAYS leaves it empty.
    Run #175 built six VMs — suse-lab-1/2, ubuntu-lab-1/2, arch-lab-1/2, every one
    of them "Creation complete" — then one base image hit the provider's 20-minute
    deadline, and this function deleted the inventory saying "the apply failed
    before any VM came up". Six machines were running at the time. The operator
    was told the opposite of what had happened."""
    try:
        meta = db.get_infra(project_id)
        iid = (meta or {}).get("inventory_id")
        if not iid:
            return False
        inv = db.get_inventory(iid)
        if not inv or inv.get("source") != "infra" or db.list_hosts(iid):
            return False
        live = _domains_in_state(project_id)
        if live is None:
            emit(f"\n-- SLEP: leaving the inventory “{inv.get('name')}” (#{iid}) alone — the "
                 f"apply failed and terraform's state could not be read, so there is no "
                 f"telling whether any VM came up. An empty inventory is tidied by hand; "
                 f"a deleted one that held running machines is not.")
            return False
        if live:
            emit(f"\n-- SLEP: keeping the inventory “{inv.get('name')}” (#{iid}) — the apply "
                 f"failed, but {len(live)} VM(s) did come up and terraform still has them.")
            emit("-- it is empty only because the 'Build inventory from VMs' step never ran. "
                 "Use the '→ Inventory' action to take in what exists, or re-run the apply "
                 "to finish the rest.")
            return False
        db.delete_inventory(iid)
        db.set_infra_inventory(project_id, None)
        emit(f"\n-- SLEP: removed the empty inventory “{inv.get('name')}” (#{iid}) — "
             f"terraform has no VMs in state, so it had no hosts to keep.")
        return True
    except Exception:  # noqa: BLE001 — never let cleanup mask the real failure
        pass
    return False



def _libvirt_uri_for(project_id: int) -> str:
    """The project's libvirt connection URI (from app), or '' if unavailable."""
    try:
        from .. import app as _app
        return _app._libvirt_uri_for_project(project_id)
    except Exception:  # noqa: BLE001
        return ""


def libvirt_acceleration(uri: str):
    """Does this hypervisor offer hardware virtualisation? -> ('kvm'|'tcg'|'unknown', detail)

    `virsh capabilities` lists a <domain type='kvm'/> under each guest arch when KVM
    is usable and only <domain type='qemu'/> when it is not. That is the question
    that matters: a host with the KVM MODULES loaded but no CPU support still shows
    qemu only, and a host whose /dev/kvm the SSH account cannot open does too --
    which is the state a VM actually runs in, rather than what /proc/cpuinfo claims.

    'unknown' when virsh is missing or the call fails: not knowing is not the same
    as knowing it is bad, and a build must not be refused on a broken probe."""
    import shutil
    import subprocess
    if not uri or not shutil.which("virsh"):
        return "unknown", "virsh is not available on the SLEP host"
    try:
        p = subprocess.run(["virsh", "-c", keydist.libvirt_uri(uri), "capabilities"],
                           capture_output=True, text=True, timeout=25,
                           env={**os.environ, "LIBVIRT_DEFAULT_URI": keydist.libvirt_uri(uri)})
    except Exception as e:  # noqa: BLE001
        return "unknown", str(e)[:200]
    if p.returncode != 0:
        return "unknown", (p.stderr or p.stdout or "").strip()[:200]
    caps = p.stdout or ""
    if "domain type='kvm'" in caps or 'domain type="kvm"' in caps:
        return "kvm", "hardware virtualisation available"
    if "domain type='qemu'" in caps or 'domain type="qemu"' in caps:
        return "tcg", "only software emulation (qemu/TCG) is offered"
    return "unknown", "could not read the hypervisor's capabilities"


def _run_quiet(cmd) -> int:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=25,
                              env=dict(os.environ)).returncode
    except Exception:  # noqa: BLE001
        return 1


def _resolve_tool(choice: str) -> str:
    """Pick the CLI: explicit per-run choice → SLEP_TF_TOOL env → auto-detect
    (prefer terraform, fall back to tofu). Either satisfies the same config."""
    choice = (choice or os.environ.get("SLEP_TF_TOOL", "")).strip().lower()

    def have(b):
        return shutil.which(b) is not None

    if choice in ("tofu", "opentofu"):
        return "tofu" if have("tofu") else "terraform"
    if choice in ("terraform", "tf"):
        return "terraform" if have("terraform") else ("tofu" if have("tofu") else "terraform")
    return "terraform" if have("terraform") else ("tofu" if have("tofu") else "terraform")


def libvirt_node_capacity(uri: str):
    """(cpus, memory_mb) the hypervisor actually has, or (0, 0) for don't-know.

    `virsh nodeinfo` reports both, it is already how SLEP reads the host's
    architecture, and it works for a local and a remote connection alike. 0 means
    "could not be read" and callers must say nothing rather than guess -- a host
    that cannot be probed right now is not a host that is known to be too small.
    """
    import re
    import shutil
    if not uri or not shutil.which("virsh"):
        return 0, 0
    try:
        p = subprocess.run(["virsh", "-c", keydist.libvirt_uri(uri), "--readonly", "nodeinfo"],
                           capture_output=True, text=True, timeout=20)
    except Exception:  # noqa: BLE001
        return 0, 0
    if p.returncode != 0:
        return 0, 0
    cpus = re.search(r"^CPU\(s\):\s*(\d+)", p.stdout, re.M)
    mem = re.search(r"^Memory size:\s*(\d+)\s*KiB", p.stdout, re.M)
    return (int(cpus.group(1)) if cpus else 0,
            int(mem.group(1)) // 1024 if mem else 0)


def _requested_footprint(project_id: int):
    """(vms, memory_mb, vcpus) this project's main.tf will ask the hypervisor for.

    Both generated shapes are handled: the single-image config writes one
    libvirt_domain with `count = var.vm_count` and `memory = var.memory`, while a
    multi-image config writes one domain PER image with literal count and memory.
    Summing per block rather than reading one variable is what makes a four-distro
    project report 4 x 2048 instead of 2048.
    """
    import re
    try:
        text = (db.project_dir(project_id) / "main.tf").read_text()
    except OSError:
        return 0, 0, 0

    def _num(expr, fallback="0"):
        expr = str(expr or "").strip().strip('"')
        m = re.match(r"var\.([A-Za-z0-9_]+)$", expr)
        if m:
            expr = str(_tf_var_default(project_id, m.group(1), fallback)).strip().strip('"')
        try:
            return int(expr)
        except (TypeError, ValueError):
            return 0

    def _field(blk, name, fallback="0"):
        m = re.search(r"^\s*" + name + r"\s*=\s*([^\n#]+)", blk, re.M)
        return _num(m.group(1) if m else fallback, fallback)

    vms = mem = cpu = 0
    for blk in re.split(r'(?=resource "libvirt_domain")', text):
        if not blk.startswith('resource "libvirt_domain"'):
            continue
        n = _field(blk, "count", "1") or 1
        vms += n
        mem += n * _field(blk, "memory", "0")
        cpu += n * _field(blk, "vcpu", "0")
    return vms, mem, cpu


def _warn_if_host_too_small(project_id: int, emit) -> None:
    """Say the arithmetic BEFORE the base images download, not after the swapping.

    SLEP planned four VMs at its 2048MB default against a host with 4096MB --
    8GB asked of 4 -- downloaded four cloud images, built them, and never
    mentioned it. The hypervisor in a lab is frequently the very box running SLOP,
    so the platform's own containers are in that budget too. Reported as "massive
    cpu and memory spikes".

    A warning, not a refusal: memory overcommit is a legitimate configuration
    (KSM, ballooning, VMs that idle), unlike the missing-KVM case next to this
    which really does make a build pointless. But it is said loudly and early,
    while the operator can still change the number.
    """
    uri = _libvirt_uri_for(project_id)
    if not uri:
        return
    vms, want_mb, want_cpu = _requested_footprint(project_id)
    if vms <= 0 or want_mb <= 0:
        return
    cpus, host_mb = libvirt_node_capacity(uri)
    if host_mb <= 0:
        return                       # unknown: say nothing rather than guess
    emit(f"-- SLEP: this project asks the hypervisor for {vms} VM(s), "
         f"{want_mb} MB of memory"
         + (f" and {want_cpu} vCPU(s)" if want_cpu else "")
         + f"; the host has {host_mb} MB"
         + (f" and {cpus} core(s)" if cpus else "") + ".")
    if want_mb > host_mb:
        emit(f"!! The VMs want {want_mb} MB and the host has {host_mb} MB. KVM will start")
        emit("!! them anyway and the host will then swap, which looks like the whole")
        emit("!! machine hanging rather than like a VM problem -- and if this hypervisor is")
        emit("!! also the box running SLOP, the platform is inside that budget too.")
        emit("!! Lower Memory (MB) in Edit VMs, or build fewer at once. Continuing.")
    elif cpus and want_cpu > cpus * 2:
        emit(f"-- Note: {want_cpu} vCPU(s) across {cpus} core(s). CPU oversubscription only")
        emit("-- slows VMs down, unlike memory, but cloud-init on all of them at once will")
        emit("-- be slow.")


def _auto_destroy_after_cancel(run: dict, tool: str, emit) -> None:
    """A canceled APPLY may have created partial infrastructure. Launch a Destroy run so
    the operator isn't left with orphaned/half-built VMs. It's a normal, visible run
    (its own log + status), reusing the apply's credential and engine (terraform/tofu).
    NOTE: destroy removes EVERYTHING in the project's state — including VMs from a prior
    apply — so this is cleanup-after-abandon, not a partial rollback."""
    import threading
    did = db.create_run(run["project_id"], "terraform", "destroy",
                        credential_id=run.get("credential_id"),
                        created_by=(run.get("created_by") or "auto"),
                        group_id=run.get("group_id") or "")
    if tool:
        stash_tool(did, tool)
    emit(f"\n-- SLEP: apply canceled — automatically running Destroy (run #{did}) to remove "
         f"any partially-created infrastructure.")
    threading.Thread(target=launch, args=(did,), daemon=True).start()


def launch(run_id: int) -> None:
    run = db.get_run(run_id)
    if not run:
        return
    log_path = db.run_log_path(run_id)
    project = db.get_project(run["project_id"])
    workdir = db.project_dir(run["project_id"])
    credential = (
        db.get_credential(run["credential_id"], include_secret=True)
        if run.get("credential_id") else None
    )
    try:
        extra_vars = json.loads(run.get("extra_vars") or "{}")
    except (TypeError, ValueError):
        extra_vars = {}
    action = (run["target"] or "").strip().lower()
    tool = _resolve_tool(pop_tool(run_id))
    name = "OpenTofu" if tool == "tofu" else "Terraform"

    db.set_run_status(run_id, "running", started=int(time.time()))
    with log_path.open("w", buffering=1) as log:
        def emit(m):
            log.write(m if m.endswith("\n") else m + "\n")

        emit(f"== SLEP run #{run_id} · project '{project['name']}' · {tool} {action} ==")
        if action not in ACTIONS:
            emit(f"!! Unknown {name} action '{action}'. Use plan, apply, or destroy.")
            db.set_run_status(run_id, "failed", exit_code=2, finished=int(time.time()))
            return
        if not any(workdir.glob("*.tf")):
            emit(f"!! No .tf files in this project — nothing for {name} to do.")
            db.set_run_status(run_id, "failed", exit_code=2, finished=int(time.time()))
            return

        # Preflight the cloud-init ISO tool. The dmacvicar/libvirt provider builds
        # each VM's cloud-init ISO by shelling out to `mkisofs` (or genisoimage /
        # xorriso). If it's missing, apply fails *after* the slow base-image
        # download — so on apply, when the config uses libvirt_cloudinit_disk,
        # check up front and fail fast with a clear, actionable message.
        if action == "apply":
            tf_text = ""
            for f in workdir.glob("*.tf"):
                try:
                    tf_text += f.read_text()
                except OSError:
                    pass
            if "libvirt_cloudinit_disk" in tf_text and not any(
                    shutil.which(b) for b in ("mkisofs", "genisoimage", "xorriso")):
                emit("!! Missing cloud-init ISO tool. The libvirt provider builds each VM's")
                emit("!! cloud-init ISO with `mkisofs` (or genisoimage / xorriso), which isn't on")
                emit("!! PATH in the SLEP container. Install genisoimage (the image bakes it in as")
                emit("!! of this release — run `slep update`), then re-apply. Failing now so you")
                emit("!! don't wait on the base-image download first.")
                db.set_run_status(run_id, "failed", exit_code=2, finished=int(time.time()))
                return

            # Say what this project is about to ask of the host, before the slow part.
            try:
                _warn_if_host_too_small(run["project_id"], emit)
            except Exception:  # noqa: BLE001 - advisory only; never block an apply
                pass

            # Preflight hardware virtualisation. A hypervisor without KVM accepts
            # every libvirt call perfectly happily -- it just runs each VM under TCG
            # software emulation, which is roughly an order of magnitude slower. The
            # build then "succeeds" and hands over machines that are unusable, with
            # nothing in the run saying why. Refuse instead: a build nobody can use
            # is not a build, and there is no TCG fallback on purpose.
            if "libvirt_domain" in tf_text:
                _uri = _libvirt_uri_for(run["project_id"])
                _accel, _why = libvirt_acceleration(_uri)
                if _accel == "tcg":
                    emit("!! This hypervisor has no hardware virtualisation.")
                    emit("!! " + _why + ", so every VM would run under software")
                    emit("!! emulation -- on the order of ten times slower, and unusable for real work.")
                    emit("!!")
                    emit("!! If the hypervisor is itself a VM, turn on nested virtualisation on ITS")
                    emit("!! host. If it is bare metal, enable VT-x/AMD-V in the firmware. If KVM is")
                    emit("!! there but this account cannot reach /dev/kvm, add it to the kvm group.")
                    emit("!! Checked on the hypervisor, not on the SLEP host:")
                    emit("!!   virsh -c " + (_uri or "<uri>") + " capabilities | grep \"domain type\"")
                    emit("!!")
                    emit("!! Refusing rather than building something that crawls. Nothing was created.")
                    db.set_run_status(run_id, "failed", exit_code=2, finished=int(time.time()))
                    return
                if _accel == "unknown":
                    emit("-- Could not confirm hardware virtualisation on the hypervisor (" + _why + ").")
                    emit("-- Carrying on: not knowing is not the same as knowing it is missing.")

            # Keep the project's cloud-init current: ensure SLEP's managed key is
            # authorized, so VMs this apply (re)creates accept the default "SLEP
            # managed key" credential — even for projects generated before the key
            # was baked in (apply reuses the on-disk cloudinit.cfg, never regens it).
            try:
                from .. import app as _app
                # Rebuild the cloud-init to the current robust format (guaranteed
                # user + keys + sshd) preserving existing keys; falls back to just
                # patching keys in if regeneration can't run.
                if not _app._refresh_infra_cloudinit(run["project_id"], emit):
                    _app._ensure_managed_key_in_cloudinit(run["project_id"], emit)
            except Exception:  # noqa: BLE001 — never block the apply over this
                pass

            # Backfill the cloud-init re-run behaviour into projects generated before it
            # existed: fold a cloud-init hash into the NoCloud instance-id and add the
            # domain's replace_triggered_by. Without this, editing the account/password
            # on an OLDER project rewrites cloudinit.cfg but the VM never re-runs it
            # (static instance-id, in-place domain update, no reboot). Idempotent — a
            # no-op once a project is current or for non-libvirt providers.
            try:
                from .. import infra as _infra
                main_tf = db.project_dir(run["project_id"]) / "main.tf"
                if main_tf.exists():
                    # variables.tf too: the single-image layout keeps its image
                    # in a variable, and the network-config repair has to know
                    # which image a cloud-init disk belongs to.
                    _vars_tf = db.project_dir(run["project_id"]) / "variables.tf"
                    patched, notes = _infra.migrate_libvirt_main_tf(
                        main_tf.read_text(),
                        _vars_tf.read_text() if _vars_tf.exists() else "")
                    if notes:
                        main_tf.write_text(patched)
                        for n in notes:
                            emit(f"-- updated infrastructure: {n}")
                    # If the disk-size patch put `var.disk_size` into main.tf, the
                    # companion variables.tf must define it or terraform errors on an
                    # undefined variable. Backfill it (default 20GB) whenever main.tf
                    # references it — idempotent, and independent of `notes` so a project
                    # already carrying the size but missing the var still gets repaired.
                    if 'var.disk_size' in patched:
                        vars_tf = db.project_dir(run["project_id"]) / "variables.tf"
                        base = vars_tf.read_text() if vars_tf.exists() else ""
                        new_vars, changed = _infra.ensure_disk_size_var(base)
                        if changed:
                            vars_tf.write_text(new_vars)
                            emit("-- updated infrastructure: added disk_size variable "
                                 "(default 20GB — edit variables.tf for any size)")
                    # If main.tf references the explicit DHCP network-config (added by
                    # patch #5 above, or by a fresh render), the file must exist or
                    # terraform errors on the missing file. Write it for older projects.
                    if 'network-config.cfg' in patched:
                        ncfg = db.project_dir(run["project_id"]) / "network-config.cfg"
                        if not ncfg.exists():
                            ncfg.write_text(_infra._NETWORK_CONFIG)
                            emit("-- updated infrastructure: wrote network-config.cfg "
                                 "(explicit DHCP so RHEL-family VMs get a lease)")
            except Exception:  # noqa: BLE001 — never block the apply over this
                pass

        env = _common.credential_env(credential, os.environ)
        env.setdefault("TF_IN_AUTOMATION", "1")

        # The libvirt provider opens its OWN ssh connection, exactly as virsh does,
        # so it needs the same keyfile=/no_tty= on the URI (see keydist.libvirt_uri)
        # or an apply cannot authenticate to a hypervisor whose "Test this host" is
        # green -- a green test that lies. Supplied as TF_VAR_uri, which overrides
        # the `default` in the project's stored variables.tf WITHOUT rewriting it, so
        # projects generated by an older SLEP are fixed too, and which still yields
        # to an explicit per-run -var-file value.
        # Deliberately NOT in extra_vars: every extra_vars value is redacted from the
        # run log (_common.secret_values), and the connection URI is the one line you
        # most need to read when an apply cannot reach the hypervisor.
        _hv_base = extra_vars.get("uri") or _libvirt_uri_for(run["project_id"])
        if _hv_base:
            _hv_auth = keydist.libvirt_uri(_hv_base)
            if _hv_auth != _hv_base:
                env["TF_VAR_uri"] = _hv_auth

        # Pass variables through a 0600 -var-file (JSON), NOT `-var k=v` on argv: a
        # value may be a secret and argv is visible to any local user via `ps`. The
        # file lives in the project workdir (already access-controlled) and is written
        # per apply; terraform reads *.auto.tfvars.json automatically, but we pass it
        # explicitly so plan/apply/destroy all see it.
        var_args = []
        if extra_vars:
            import json as _json
            vf = workdir / "slep.auto.tfvars.json"
            fd = os.open(str(vf), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, _json.dumps(extra_vars).encode())
            finally:
                os.close(fd)
            var_args = ["-var-file", str(vf)]
        # Secret values must not be echoed into the (viewer-readable) run log.
        # The credential's values belong here as much as extra_vars do: the cloud
        # secret is in this process's environment and `terraform plan` prints
        # resource attributes, so a provider error or a printed attribute can put
        # ARM_CLIENT_SECRET in a log any authenticated viewer can open.
        redact = _common.secret_values(credential, extra_vars)

        def run_action(upgrade: bool, refresh: bool = True) -> int:
            init = [tool, "init", "-input=false", "-no-color"]
            if upgrade:
                init.append("-upgrade")
            # init too: a backend-config failure quotes what it was given.
            rc = _common.stream(init, workdir, env, log, redact=redact, run_id=run_id)
            if rc != 0:
                emit(f"\n== {tool} init failed: exit {rc} ==")
                return rc
            # -refresh=false skips reading current state from the hypervisor (used by
            # the tier-4 self-heal to get past a guest-agent refresh error).
            ref = [] if refresh else ["-refresh=false"]
            if action == "plan":
                cmd = [tool, "plan", "-input=false", "-no-color", *ref, *var_args]
            elif action == "apply":
                # How many resources may start at once is a DEADLINE question, not a
                # speed one -- see _apply_parallelism. One while an image still has to
                # be downloaded, terraform's default once they are built and kept.
                par = _apply_parallelism(run["project_id"], emit)
                cmd = [tool, "apply", "-input=false", "-auto-approve", "-no-color",
                       f"-parallelism={par}", *ref, *var_args]
            else:  # destroy
                # KEEP THE BASE IMAGES -- see _destroy_targets. Targeted by resource
                # address, so it is a few flags whether a group builds 2 VMs or 200.
                tgts = None if _destroy_untargeted[0] else _destroy_targets(run["project_id"])
                if tgts is None:
                    cmd = [tool, "destroy", "-input=false", "-auto-approve", "-no-color",
                           *ref, *var_args]
                elif not tgts:
                    emit("-- SLEP: nothing left to destroy but the shared base image(s), "
                         "which are kept so the next build clones them instead of "
                         "re-downloading. To clear them, change the group's image (terraform "
                         "replaces it) or remove the volume on the hypervisor: "
                         "virsh vol-delete <name>-base.qcow2 --pool <pool>.")
                    return 0
                else:
                    emit(f"-- SLEP: destroying {len(tgts)} resource group(s); the shared base "
                         f"image(s) stay, so the next apply clones them instead of "
                         f"re-downloading ~1-2 GB each.")
                    cmd = [tool, "destroy", "-input=false", "-auto-approve", "-no-color",
                           *[f"-target={t}" for t in tgts], *ref, *var_args]
            return _common.stream(cmd, workdir, env, log, redact=redact, run_id=run_id)

        def _log_has(sigs) -> bool:
            try:
                tail = log_path.read_text()[-8000:]
            except OSError:
                tail = ""
            return any(s in tail for s in sigs)

        def _mismatch() -> bool:
            try:
                tail = log_path.read_text()[-8000:]
            except OSError:
                tail = ""
            return any(sig in tail for sig in _SCHEMA_MISMATCH)

        # What the destroy means to KEEP, recorded before it runs so the claim can
        # be checked against the result rather than asserted. See the check below.
        _base_before = (_kept_base_volumes(run["project_id"])
                        if action == "destroy" else set())
        # AND WHICH MACHINES EXIST, by name, recorded the same way and for the
        # same reason: so what the destroy removed can be read off the result
        # instead of assumed from the exit code.
        _vms_before = (_domain_names_in_state(run["project_id"])
                       if action == "destroy" else None)
        # Set when the targeted destroy has already been tried and failed, so the
        # retry below builds the plain command instead of the same one again.
        _destroy_untargeted = [False]

        rc = run_action(upgrade=False)

        # A TARGETED DESTROY MUST NEVER BE WORSE THAN A PLAIN ONE. Keeping the
        # base images is an optimisation; the destroy itself is the job. If
        # targeting is what broke it, fall back once to the destroy this step
        # always used to run -- that gives up the saving (the next apply
        # re-downloads, as it did before) and gets the operator their teardown.
        # If the failure had nothing to do with targeting, the plain run fails
        # the same way and nothing is lost but one retry.
        if action == "destroy" and rc != 0 and _base_before:
            emit("\n-- SLEP: the targeted destroy failed. Retrying as a plain destroy, which "
                 "also removes the shared base image(s) — the teardown matters more than "
                 "saving the download.")
            _destroy_untargeted[0] = True
            rc = run_action(upgrade=False)

        # Self-heal tier 1 — stale provider lock: if the action failed with schema-
        # mismatch errors and a lock file is present, re-init with -upgrade (which
        # re-resolves the lock against the config's version constraints) and retry
        # once. This is what makes a `destroy` work again after a provider whose
        # schema drifted from the config got pinned in .terraform.lock.hcl.
        if rc != 0 and (workdir / ".terraform.lock.hcl").exists() and _mismatch():
            emit("\n-- provider schema mismatch detected (stale .terraform.lock.hcl?).")
            emit(f"-- re-resolving providers with `{tool} init -upgrade` and retrying {action} --\n")
            rc = run_action(upgrade=True)

        # Self-heal tier 2 — poisoned provider cache: a corrupt/stub provider plugin
        # in the project's local .terraform cache survives `-upgrade` (it still
        # satisfies the version constraint, so init reports "using previously-
        # installed …" and reuses it). Wipe the .terraform dir + lock and re-init
        # from scratch so a clean provider is downloaded, then retry once. State
        # (terraform.tfstate) is deliberately left untouched.
        if rc != 0 and _mismatch():
            emit("\n-- still schema-mismatched after -upgrade — the cached provider plugin looks corrupt.")
            emit("-- clearing the local provider cache (.terraform + lock) and re-initialising clean --\n")
            shutil.rmtree(workdir / ".terraform", ignore_errors=True)
            (workdir / ".terraform.lock.hcl").unlink(missing_ok=True)
            rc = run_action(upgrade=False)
            if rc != 0 and _mismatch():
                emit("\n-- STILL schema-mismatched after a clean re-download. This is a provider")
                emit("-- major-version schema change, not a bad download: the config's HCL syntax")
                emit("-- doesn't match the resolved provider version. Pin the provider to a compatible")
                emit("-- version in required_providers (e.g. a tighter version constraint), then apply.")
                emit("-- (dmacvicar/libvirt 0.9.x rewrote its resource schema vs 0.7/0.8.) --")

        # Self-heal tier 3 — orphaned libvirt objects from a partial apply. A run
        # that died mid-apply can leave the domain '<name>' and/or its cloud-init
        # ISO '<name>-ci.iso' on the hypervisor WITHOUT recording them in state, so
        # the next apply dies with "domain '<name>' already exists" or "storage
        # volume '<name>-ci.iso' exists already". SLEP owns those names (it just
        # tried to create them and regenerates the cloud-init every apply), so the
        # orphans are safe to remove. Clean whatever the log names and retry — up to
        # twice, because the domain and ISO collisions can surface one after the
        # other (undefine the domain first, then its ISO). Disk volumes are never
        # touched here.
        if rc != 0 and action == "apply":
            for _heal in range(2):
                doms = _orphan_domains(log_path)
                isos = _orphan_cloudinit_isos(log_path)
                if not doms and not isos:
                    break
                cleaned = False
                if doms:
                    emit(f"\n-- stale libvirt domain(s) left by an earlier partial apply: "
                         f"{', '.join(doms)}.")
                    cleaned = _delete_libvirt_domains(run["project_id"], doms, emit) or cleaned
                if isos:
                    emit(f"\n-- stale cloud-init ISO(s) left by an earlier partial apply: "
                         f"{', '.join(isos)}.")
                    cleaned = _delete_libvirt_volumes(run["project_id"], isos, emit) or cleaned
                if not cleaned:
                    break
                emit("-- retrying apply after cleanup --\n")
                rc = run_action(upgrade=False)
                if rc == 0:
                    break

        # Self-heal tier 4 — a domain whose STATE carries qemu_agent=true (baked in by
        # an earlier SLEP release that briefly set it) cannot be REFRESHED when the
        # guest agent isn't connected: plan/refresh dies with "Guest agent is not
        # responding" before it can even apply the change that removes qemu_agent.
        # Retry once with -refresh=false so terraform skips the agent query, diffs the
        # current config (which no longer sets qemu_agent — migrate_libvirt_main_tf
        # stripped it) against state, and applies the removal. After that, future
        # refreshes read the VM address from the DHCP lease instead of the agent.
        if rc != 0 and action in ("apply", "destroy") and _log_has(_AGENT_REFRESH_ERR):
            emit("\n-- a VM's saved state still expects the QEMU guest agent (left by an")
            emit("-- earlier release) and the agent isn't connected, so the refresh can't run.")
            emit(f"-- retrying {action} with -refresh=false to drop that expectation --\n")
            rc = run_action(upgrade=False, refresh=False)

        # Said LAST, after every self-heal has had its turn, so a retry that
        # succeeded never prints advice about a failure that no longer exists.
        if rc != 0 and action == "apply" and _log_has(_NO_IP_ERR):
            for _ln in _no_ip_guidance(run["project_id"]):
                emit(_ln)

        if rc != 0 and action == "apply" and _log_has(_VOLUME_DEADLINE_ERR):
            for _ln in _deadline_guidance(run["project_id"], log_path):
                emit(_ln)

        # After a successful apply of a Create-Infrastructure project, read the new
        # VMs into the project's own inventory automatically — so they're immediately
        # targetable by Ansible with no manual "→ Inventory" step. Best-effort:
        # a non-infra project or a not-yet-ready output just skips silently.
        # Stopped by an operator (POST /runs/{id}/cancel killed the child): record
        # the run as canceled, not failed, and skip the post-apply inventory build.
        if _common.is_stopped(run_id):
            _common.clear_stop(run_id)
            emit("\n== canceled by operator ==")
            db.set_run_status(run_id, "canceled", exit_code=rc or 130, finished=int(time.time()))
            if action == "apply":
                try:
                    _auto_destroy_after_cancel(run, tool, emit)
                except Exception:  # noqa: BLE001
                    pass
            return

        if action == "apply" and rc == 0:
            try:
                from .. import app as _app
                built = _app._autobuild_infra_inventory(run["project_id"], run=run, emit=emit)
                if built:
                    iid, iname, n = built
                    if n > 0:
                        emit(f"\n-- SLEP: added {n} VM(s) to inventory “{iname}” (#{iid}) — "
                             f"the next Ansible step will target them.")
                        # Confirm SLEP can log into the new VMs with its managed key
                        # (through the jump host) right now, so a connect failure
                        # shows here instead of surfacing as a confusing UNREACHABLE
                        # on the next step.
                        _app._verify_infra_key_access(run["project_id"], iid, emit)
                    else:
                        # VMs exist in the output but none had a usable address —
                        # almost always libvirt IPs not assigned yet (DHCP / guest
                        # agent). Say so, since an empty inventory otherwise fails
                        # the next step with a confusing "nothing to target".
                        emit(f"\n-- SLEP: inventory “{iname}” (#{iid}) got 0 hosts — the VMs "
                             f"applied but have no IP yet (libvirt assigns addresses via "
                             f"DHCP/guest-agent after boot). Wait for them to come up, then "
                             f"re-run the Ansible step (or the '→ Inventory' action).")
            except Exception:  # noqa: BLE001 — never fail the apply over this
                pass

        # A Create-Infrastructure apply that FAILED: drop an inventory that was
        # created for this provision but never got hosts (see _cleanup_empty_infra_inventory).
        if action == "apply" and rc != 0:
            _cleanup_empty_infra_inventory(run["project_id"], emit)

        # A libvirt DESTROY: terraform only removes what's in state, so sweep the
        # hypervisor for this project's leftover domains/volumes (orphans from an
        # earlier partial apply, the shared base volume, cloud-init ISOs) so destroy
        # is a true clean slate. Runs whether terraform destroy succeeded or not —
        # by-name removal is safe either way. Scoped to this project's prefix + pool.
        if action == "destroy":
            # DID THE IMAGES ACTUALLY SURVIVE? A targeted destroy spares the base
            # images because terraform does not destroy a target's dependencies
            # and the base volume is upstream of every disk that clones it. That
            # is the premise the whole change rests on, so it is CHECKED rather
            # than trusted: if the images are gone, the next apply re-downloads
            # them -- no worse than before this change, but the operator should
            # hear it from the run and not from a twenty-minute wait.
            if _base_before:
                still = _kept_base_volumes(run["project_id"])
                lost = sorted(_base_before - still)
                if lost:
                    emit(f"\n-- SLEP: the destroy removed base image(s) it meant to keep "
                         f"({', '.join(lost)}). The next apply will download them again, as "
                         f"it did before. Nothing is broken -- but the saving is not there, "
                         f"so say so rather than leave you waiting on it.")
                elif still:
                    emit(f"-- SLEP: {len(still)} base image(s) survived the destroy as "
                         f"intended; the next apply clones them.")
            # WHATEVER WAS DESTROYED COMES OUT OF THE CONTROLLER -- including
            # after a destroy that failed part-way.
            #
            # A destroyed VM cannot disenroll itself: disenroll_agent.sh runs ON
            # the host and signs with the agent secret in its state file, and
            # both went with the disk. So nothing ever told the Controller, and
            # the next build enrolled the same hostnames on new DHCP leases as
            # brand-new agents beside the dead ones. Two runs, sixteen records
            # for eight machines.
            #
            # THIS USED TO BE GATED ON rc == 0, and the names came from the whole
            # project inventory. Both are wrong for the case that actually
            # happens: a destroy that tears down six machines of eight and then
            # fails leaves six dead agents enrolled for ever, because the exit
            # code was not zero and nothing asked what had already gone.
            #
            # Terraform records what it destroyed by REMOVING IT FROM STATE, one
            # resource at a time, whatever happens afterwards. So the names that
            # were in state before and are not in it now are exactly the
            # casualties -- a fact about what happened, not an inference from
            # the exit code. A clean destroy still reaches every machine, since
            # all of them leave state.
            _vms_after = _domain_names_in_state(run["project_id"])
            _inv = []
            if _vms_before is None or _vms_after is None:
                # Only needed for the fallback, and it must be read BEFORE the
                # reconcile below empties it.
                try:
                    from .. import app as _app
                    _inv = [h.get("name") for h in
                            _app._infra_inventory_hosts(run["project_id"])]
                except Exception:  # noqa: BLE001
                    _inv = []
            _gone = _casualties(_vms_before, _vms_after, rc, _inv)
            if _gone:
                try:
                    from .. import app as _app
                    _app._disenroll_infra_hosts(run["project_id"], _gone, emit=emit)
                except Exception:  # noqa: BLE001 — a destroy is not failed by this
                    pass
            if rc == 0:
                # THE MACHINES ARE GONE; TAKE THEM OUT OF THE INVENTORY. Without
                # this they stayed listed for ever, and the next pipeline's
                # Ansible step tried to reach every one of them -- a run that
                # built one VM reported 8/9 failed and cancelled its Enroll step,
                # so the machine that DID build was never registered.
                #
                # Still gated on success, deliberately, and unlike the disenroll
                # above: emptying the inventory after a PARTIAL destroy would
                # drop the machines that survived it, and those are still real.
                try:
                    from .. import app as _app
                    _app._reconcile_project_inventory(run["project_id"], [], emit=emit)
                except Exception:  # noqa: BLE001 — never mask the destroy result
                    pass
            try:
                swept = _deep_destroy_libvirt(run["project_id"], emit)
                if swept and rc != 0:
                    # terraform choked (likely on the very orphans we just removed) —
                    # the sweep cleaned them, so the project is now actually empty.
                    emit("-- terraform destroy reported an error, but the sweep removed the "
                         "leftovers, so the hypervisor is now clean for this project.")
            except Exception:  # noqa: BLE001 — never mask the destroy result
                pass

        emit(f"\n== finished: exit code {rc} ==")
        db.set_run_status(run_id, "success" if rc == 0 else "failed",
                          exit_code=rc, finished=int(time.time()))
