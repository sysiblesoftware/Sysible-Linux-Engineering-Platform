"""Create Infrastructure — a form-driven Terraform VM builder.

The console shows menus (from PROVIDERS below); this module turns the selections
into a real Terraform project (main.tf / variables.tf / outputs.tf + a cloud-init
file) written into a SLEP project. Every provider emits a normalized
`output "sysible_hosts"` — a list of {name, ip, user} — so after `terraform apply`
the auto-enroll step can read the created VMs back and register them in a
connected Sysible Controller (see app.py /infra/{id}/enroll).

The generated HCL is deliberately plain and variable-driven so it reads well in
the IDE and is easy to tweak by hand afterwards.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess

# ---- option schema shown as menus in the console ---------------------------
# type: "select" (choices), "number", "text", "textarea". `default` seeds the form.
_COUNT = {"key": "count", "label": "How many VMs", "type": "number", "default": 1}
_PREFIX = {"key": "name_prefix", "label": "Name prefix", "type": "text", "default": "app"}
_HOSTNAME = {"key": "hostname", "label": "Hostname (base name set on the VMs)", "type": "text",
             "default": "",
             "help": "The OS hostname the VMs boot with, numbered per VM (web-1, web-2, …). "
                     "Leave it empty to use the name prefix, so a machine answers to the same "
                     "name the inventory and the Controller know it by. "
                     "Set per-VM via the cloud-init meta-data."}
# A SINGLE VM USED TO GET THE BARE NAME, unsuffixed ("sysible", not "sysible-1"),
# while sysible_hosts called it "<name_prefix>-1". So at count=1 there was NO
# value of this field that made the OS hostname match the name SLEP itself uses:
# the machine enrolled under one name and sat in the inventory under another.
# Numbering is now unconditional, which is what groups mode has always done --
# there the group name IS the hostname, always suffixed.
# libvirt only: how the provider learns each VM's IP after boot. On a libvirt-managed
# NAT network the IP is read from libvirt's own DHCP lease (the reliable default). On a
# network BRIDGED to the host LAN, the VMs get their IPs from the LAN's DHCP server,
# which libvirt cannot see — so the QEMU guest agent (installed on first boot) reports
# the IP instead. Picking the wrong one is the classic "couldn't retrieve IP address of
# domain" apply failure.
_NET_MODE = {"key": "net_mode", "label": "How the VMs get their IP address", "type": "select",
             "default": "nat", "choices": ["nat", "bridge"],
             "help": "nat — the network is a libvirt-managed NAT network with its own DHCP (the provider "
                     "reads the IP from libvirt's lease; the reliable default, e.g. the 'default' network). "
                     "bridge — the network is bridged onto your host LAN and VMs get IPs from the LAN's "
                     "DHCP, which libvirt can't read; the QEMU guest agent reports the IP instead. The VMs "
                     "install the agent on first boot, so a bridged first apply can take a couple minutes "
                     "longer while it comes up."}
# HOW LONG TO WAIT FOR THE FIRST BOOT, and why this is a field at all.
#
# `wait_for_lease = true` blocks the create until the VM appears in libvirt's
# DHCP lease table. The deadline for that is the resource's CREATE timeout, and
# dmacvicar/libvirt declares it as five minutes
# (libvirt/resource_libvirt_domain.go: Timeouts{Create: schema.DefaultTimeout(5 *
# time.Minute)}), consumed by the lease wait at libvirt/domain.go:
# Timeout: rd.Timeout(schema.TimeoutCreate). Five minutes is the whole budget for
# define + start + boot + cloud-init + DHCP.
#
# Reported twice from one host: Arch VMs timing out at "Still creating...
# [4m50s elapsed]" while ubuntu, suse and rocky succeeded. Both domains were
# running, their qemu logs were clean, their disks and cloud-init ISOs were
# attached, and -cpu host confirmed the CPU. Nothing had failed -- eight VMs with
# one vCPU each, all booting at once, and the slowest image crossed five minutes.
#
# `timeouts { create = ... }` is the only lever on this line, and the provider
# documents it nowhere: website/docs/r/domain.html.markdown describes
# wait_for_lease without mentioning a duration at all. `create` is also the ONLY
# key the resource accepts -- it declares no Update or Delete -- so `update` or
# `delete` here would fail validation.
#
# Pinned to ~> 0.7.0, so this applies. The 0.9.x rewrite drops both
# `wait_for_lease` and the timeouts block for a per-interface
# `wait_for_ip { timeout = ... }`; moving there is a config rewrite, not a bump.
_BOOT_WAIT = {"key": "boot_wait", "label": "Wait for first boot (minutes)",
              "type": "select", "default": "15",
              "choices": ["5", "10", "15", "30", "45"],
              "help": "How long to wait for a new VM to come up and take a DHCP "
                      "address before giving up. The provider's own default is 5, "
                      "which several VMs booting at once on a small host can "
                      "exceed -- the apply then fails on a VM that was only slow. "
                      "Raising it also means a genuinely broken VM takes this long "
                      "to report."}
# WHICH PYTHON ANSIBLE SHOULD USE ON THESE VMs, chosen BEFORE the build.
#
# Reported as "I get this error all the time", on VMs this platform had just
# created: every task on the openSUSE pair died with a SyntaxError on
# `from __future__ import annotations` in AnsiballZ_setup.py, while the Rocky
# box was fine. That import needs Python 3.7+, every module Ansible ships starts
# with it, and Leap's /usr/bin/python3 is 3.6 -- so on those images EVERY task
# fails identically, before the playbook does anything.
#
# The remedy is one Ansible host variable, and SLEP already writes host
# variables into the inventory. But the answer to "just set it on the host" was
# "I wouldn't be able to do that during the build", which is exactly right: the
# VMs do not exist until the apply runs, and the inventory is generated from its
# output. There is no host to set anything on until it is too late.
#
# So it is set on the GROUP, before the build, and every VM that group creates
# carries it. Empty keeps Ansible's own discovery, which is right for images
# whose default python is new enough.
_PY_INTERPRETER = {
    "key": "python_interpreter",
    "label": "Ansible Python interpreter (optional)",
    "type": "text", "default": "",
    "help": "Leave empty and these VMs get /usr/local/bin/python3-sysible, "
            "which SLEP links at first boot to whichever Python >= 3.9 the "
            "image turned out to have -- correct on every image without naming "
            "a version, and the reason openSUSE Leap (whose /usr/bin/python3 is "
            "3.6) no longer needs anything typed here. Give a path to override "
            "it, or the word 'discover' to use Ansible's own interpreter "
            "discovery instead. Written as ansible_python_interpreter on every "
            "VM this group makes.",
}
_SSH_USER = {"key": "ssh_user", "label": "Login user", "type": "text", "default": "ubuntu"}
_SSH_KEY = {"key": "ssh_public_key", "label": "Deploy SSH public key (for SLEP access)",
            "type": "textarea", "default": "", "help": "Paste an ssh-ed25519/ssh-rsa public key. Optional."}
_SSH_PASSWORD = {"key": "ssh_password", "label": "Login password (optional — enables password SSH)",
                 "type": "password", "default": "",
                 "help": "Set a password for the login user and turn ON password SSH. Leave blank for "
                         "key-only. A password, or secrets.NAME to take one from Secrets. Stored "
                         "hashed (SHA-512) in the VM's cloud-init, not in plaintext."}
# The CLOUD RESOURCE TAG, and nothing else. Terraform puts it in
# `tags = [var.environment, "slep"]` and `Environment = var.environment` across
# every renderer below — it names the resources in the cloud console, and has
# nothing to do with which Controller group an agent enrolls into.
#
# It used to say "(Controller group)", which is where this went wrong: an
# operator read that, typed their Controller environment here, and the panel
# then threw it away — the submit overwrote this key with the Controller
# environment picker's value, or with "" when enrolment was off. Two different
# things were sharing one key and the label pointed at the wrong one. The group
# to enroll into is `controller_environment` now.
# "in your cloud" was wrong for half the providers it is shown to: libvirt is a
# hypervisor on your own network and Proxmox is a box in the rack. One option,
# six providers, so the wording has to hold for all of them.
_ENV = {"key": "environment", "label": "Environment tag (names the resources this run creates)",
        "type": "text", "default": "production",
        "help": "Tags the created resources, e.g. dev / staging / production. "
                "Not the Controller environment — that is chosen further down."}

# Architecture tokens as distros actually spell them in cloud-image paths. x86_64
# and amd64 name the same machine; aarch64 and arm64 name the same machine. Both
# spellings turn up in the wild, sometimes in the same URL.
_ARCH_TOKENS = {
    "x86_64": "x86_64", "amd64": "x86_64", "x86-64": "x86_64",
    "aarch64": "aarch64", "arm64": "aarch64",
}


def image_arch(url: str) -> str:
    """The machine architecture a cloud image URL is for, or "" if it doesn't say.

    Read out of the path and filename, because that is the only thing available
    before committing to a multi-gigabyte download. Returns the canonical kernel
    spelling (x86_64 / aarch64) so it can be compared straight against what
    `virsh nodeinfo` reports for the hypervisor.

    "" means "this URL does not say", NOT "any architecture will do". An
    operator's own URL may carry no token at all, and a URL carrying two
    CONFLICTING tokens (a mirror path that disagrees with the filename) also
    returns "" -- guessing in either case would be worse than admitting it is
    unknown, because the caller's job is to block only a mismatch it is sure of.
    """
    import re
    found = {_ARCH_TOKENS[t] for t in re.split(r"[^A-Za-z0-9_]+", (url or "").lower())
             if t in _ARCH_TOKENS}
    return found.pop() if len(found) == 1 else ""


def normalize_arch(name: str) -> str:
    """Canonicalize an architecture name, or "" if it isn't one we know.

    amd64 and x86_64 are one machine, arm64 and aarch64 are another, and which
    spelling you get depends on who is being asked -- `virsh nodeinfo` says
    x86_64, a Debian image URL says amd64. Normalizing both sides is what lets
    them be compared at all.
    """
    return _ARCH_TOKENS.get((name or "").strip().lower(), "")


# Curated catalog of common cloud images (generic/-cloud qcow2 with cloud-init),
# offered as a picker so the operator doesn't hunt for URLs. Each uses the distro's
# stable "latest/current" path so it tracks point releases.
#
# EVERY ENTRY CARRIES ITS ARCH, and nothing here is arch-neutral: a cloud image is
# a disk image built for one machine, and an aarch64 hypervisor cannot boot an
# x86_64 one. It fails as a VM that never finishes booting -- no installer, no
# error from the download, nothing that names the cause. Before this the catalog
# was x86_64 only, said so in a comment nobody reading the picker could see, and
# was offered unchanged to operators whose hypervisor was aarch64.
#
# The aarch64 entries stop at Ubuntu because those are the two whose URLs I could
# actually fetch from where this was written; every other image host here is
# unreachable from that network, including for the x86_64 URLs already shipping.
# Rather than add eight more by pattern-matching the x86_64 paths and calling them
# checked, they are left out: an operator on aarch64 pastes a URL, and
# image_arch() + the hypervisor check still protect them if it is the wrong one.
# ------------------------------------------------------------- artifact cache
# Base images are big and get fetched again on every fresh apply. artifacts/ in
# this repo runs a caching mirror; when it is configured, a known upstream URL is
# rewritten to it here.
#
# THE HYPERVISOR FETCHES THE IMAGE, NOT SLEP. `source` on a libvirt_volume is a
# URL libvirtd opens itself, on the hypervisor host. So the cache has to be
# reachable FROM THERE, and SLEP being able to reach it proves nothing -- which is
# why this is a full base URL the operator sets, not a flag that turns on a guess.
#
# OFF unless SYSIBLE_ARTIFACTS_URL is set, so every project that exists today
# generates byte-identical Terraform until somebody opts in.
#
# One entry per host in CLOUD_IMAGES below, plus HashiCorp's releases. A host
# that is offered in the picker but missing here would quietly keep downloading
# from upstream while appearing to be covered, so a test checks the two lists
# against each other -- and against the locations the cache actually serves,
# because a path with no nginx location behind it is a 404 at apply time.
_ARTIFACT_PREFIXES = (
    ("https://cloud-images.ubuntu.com/", "/ubuntu/"),
    ("https://cloud.debian.org/", "/debian/"),
    ("https://geo.mirror.pkgbuild.com/images/", "/arch/"),
    ("https://download.rockylinux.org/pub/rocky/", "/rocky/"),
    ("https://repo.almalinux.org/", "/alma/"),
    ("https://cloud.centos.org/", "/centos/"),
    ("https://download.fedoraproject.org/pub/fedora/linux/", "/fedora/"),
    ("https://download.opensuse.org/", "/opensuse/"),
    ("https://releases.hashicorp.com/", "/hashicorp/"),
)


def artifact_cache_url(url: str, base: str = None) -> str:
    """Rewrite a known upstream image URL to the local artifact cache.

    Returns the URL UNCHANGED when no cache is configured, when it is not one the
    cache fronts, or when it already points at the cache. Safe to apply to
    anything, including a URL an operator typed by hand -- which matters, because
    this runs over whatever is in the spec, not over a vetted list.

    Idempotent on purpose: a spec saved after one rewrite comes back through here
    on the next generate, and a second pass must not nest the path inside itself.
    """
    if base is None:
        base = os.getenv("SYSIBLE_ARTIFACTS_URL", "")
    base = (base or "").strip().rstrip("/")
    url = (url or "").strip()
    if not base or not url:
        return url
    if url.startswith(base + "/"):
        return url
    for upstream, path in _ARTIFACT_PREFIXES:
        if url.startswith(upstream):
            return base + path + url[len(upstream):]
    return url


CLOUD_IMAGES = [
    {"label": "Ubuntu 24.04 LTS (Noble)", "url": "https://cloud-images.ubuntu.com/noble/current/noble-server-cloudimg-amd64.img", "arch": "x86_64"},
    {"label": "Ubuntu 22.04 LTS (Jammy)", "url": "https://cloud-images.ubuntu.com/jammy/current/jammy-server-cloudimg-amd64.img", "arch": "x86_64"},
    {"label": "Debian 12 (Bookworm)", "url": "https://cloud.debian.org/images/cloud/bookworm/latest/debian-12-generic-amd64.qcow2", "arch": "x86_64"},
    {"label": "Debian 11 (Bullseye)", "url": "https://cloud.debian.org/images/cloud/bullseye/latest/debian-11-generic-amd64.qcow2", "arch": "x86_64"},
    {"label": "Rocky Linux 9", "url": "https://download.rockylinux.org/pub/rocky/9/images/x86_64/Rocky-9-GenericCloud-Base.latest.x86_64.qcow2", "arch": "x86_64"},
    {"label": "Rocky Linux 8", "url": "https://download.rockylinux.org/pub/rocky/8/images/x86_64/Rocky-8-GenericCloud-Base.latest.x86_64.qcow2", "arch": "x86_64"},
    {"label": "AlmaLinux 9", "url": "https://repo.almalinux.org/almalinux/9/cloud/x86_64/images/AlmaLinux-9-GenericCloud-latest.x86_64.qcow2", "arch": "x86_64"},
    {"label": "AlmaLinux 8", "url": "https://repo.almalinux.org/almalinux/8/cloud/x86_64/images/AlmaLinux-8-GenericCloud-latest.x86_64.qcow2", "arch": "x86_64"},
    {"label": "CentOS Stream 9", "url": "https://cloud.centos.org/centos/9-stream/x86_64/images/CentOS-Stream-GenericCloud-9-latest.x86_64.qcow2", "arch": "x86_64"},
    {"label": "Fedora 40 Cloud", "url": "https://download.fedoraproject.org/pub/fedora/linux/releases/40/Cloud/x86_64/images/Fedora-Cloud-Base-Generic.x86_64-40-1.14.qcow2", "arch": "x86_64"},
    {"label": "openSUSE Leap 15.6", "url": "https://download.opensuse.org/distribution/leap/15.6/appliances/openSUSE-Leap-15.6-Minimal-VM.x86_64-Cloud.qcow2", "arch": "x86_64"},
    # Arch's official cloud image, from the arch-boxes project. "latest" is a
    # stable unversioned alias beside the dated builds, so this tracks releases
    # instead of pinning one; verified, it answers 206 to a ranged request. Arch
    # proper is x86_64 only -- Arch Linux ARM is a separate project and ships no
    # equivalent cloud-init qcow2 -- so there is no aarch64 entry to pair with it.
    {"label": "Arch Linux", "url": "https://geo.mirror.pkgbuild.com/images/latest/Arch-Linux-x86_64-cloudimg.qcow2", "arch": "x86_64"},
    {"label": "Ubuntu 24.04 LTS (Noble)", "url": "https://cloud-images.ubuntu.com/noble/current/noble-server-cloudimg-arm64.img", "arch": "aarch64"},
    {"label": "Ubuntu 22.04 LTS (Jammy)", "url": "https://cloud-images.ubuntu.com/jammy/current/jammy-server-cloudimg-arm64.img", "arch": "aarch64"},
]

PROVIDERS = {
    "aws": {
        "label": "AWS EC2",
        "blurb": "Elastic Compute Cloud instances. Needs AWS credentials (attach a cloud credential).",
        "options": [
            _COUNT, _PREFIX,
            {"key": "region", "label": "Region", "type": "select", "default": "us-east-1",
             "choices": ["us-east-1", "us-east-2", "us-west-1", "us-west-2", "eu-west-1", "eu-central-1", "ap-southeast-1", "ap-south-1"]},
            {"key": "instance_type", "label": "Instance type", "type": "select", "default": "t3.micro",
             "choices": ["t3.micro", "t3.small", "t3.medium", "t3.large", "t3.xlarge", "m5.large", "m5.xlarge", "c5.large"]},
            {"key": "ami", "label": "AMI id", "type": "text", "default": "ami-0c7217cdde317cfec",
             "help": "Default is Ubuntu 22.04 (us-east-1). Change per region."},
            {"key": "disk_size", "label": "Root disk (GB)", "type": "number", "default": 20},
            _SSH_USER, _SSH_KEY, _ENV,
        ],
    },
    "digitalocean": {
        "label": "DigitalOcean",
        "blurb": "Droplets. Needs a DigitalOcean API token (attach a cloud credential: DIGITALOCEAN_TOKEN=…).",
        "options": [
            _COUNT, _PREFIX,
            {"key": "region", "label": "Region", "type": "select", "default": "nyc3",
             "choices": ["nyc1", "nyc3", "sfo3", "ams3", "fra1", "lon1", "sgp1", "tor1", "blr1"]},
            {"key": "size", "label": "Droplet size", "type": "select", "default": "s-1vcpu-1gb",
             "choices": ["s-1vcpu-1gb", "s-1vcpu-2gb", "s-2vcpu-2gb", "s-2vcpu-4gb", "s-4vcpu-8gb"]},
            {"key": "image", "label": "Image", "type": "select", "default": "ubuntu-22-04-x64",
             "choices": ["ubuntu-22-04-x64", "ubuntu-24-04-x64", "debian-12-x64", "rockylinux-9-x64", "fedora-40-x64"]},
            {"key": "ssh_user", "label": "Login user", "type": "text", "default": "root"},
            _SSH_KEY, _ENV,
        ],
    },
    "libvirt": {
        "label": "libvirt (KVM/QEMU)",
        "blurb": "KVM/QEMU VMs via the dmacvicar/libvirt provider, on a local or remote hypervisor. Set the connection URI, base image + pool below.",
        "options": [
            {"key": "uri", "label": "Hypervisor connection URI", "type": "text", "default": "qemu:///system",
             "help": "Local host: qemu:///system. Remote KVM host over SSH: qemu+ssh://root@kvm-host/system "
                     "(the SLEP host needs SSH access + a key to that hypervisor). Also qemu+tcp:// / qemu+tls://."},
            _COUNT, _PREFIX,
            # 512/768 are here because a lab hypervisor is often the box running SLOP
            # itself: four VMs at the 2048 default is 8GB asked of a 4GB host, which
            # KVM will start and the host will then swap through. These cloud images
            # boot and run cloud-init in 512MB.
            {"key": "memory", "label": "Memory (MB)", "type": "select", "default": "2048",
             "choices": ["512", "768", "1024", "2048", "4096", "8192", "16384"]},
            {"key": "vcpu", "label": "vCPUs", "type": "select", "default": "2", "choices": ["1", "2", "4", "8"]},
            {"key": "disk_size", "label": "Root disk (GB)", "type": "number", "default": 20,
             "help": "The VM's root disk. Cloud images ship a tiny (~2GB) root, so pick enough headroom "
                     "for packages — the copy-on-write clone is grown to this and cloud-init's growpart "
                     "expands the filesystem to fill it on first boot."},
            {"key": "pool", "label": "Storage pool", "type": "text", "default": "default"},
            {"key": "base_volume", "label": "Existing pool volume (optional — skips download)", "type": "text",
             "default": "",
             "help": "Name of a cloud image ALREADY in the pool on the hypervisor "
                     "(e.g. jammy.qcow2). When set, each VM's disk is a copy-on-write clone of it — "
                     "nothing is downloaded or uploaded, and the base-image URL below is ignored."},
            {"key": "base_image", "label": "Base image URL", "type": "text",
             "default": "https://cloud-images.ubuntu.com/jammy/current/jammy-server-cloudimg-amd64.img",
             "help": "Used only when no existing pool volume is given: downloaded once into a shared "
                     "base volume, cached on the hypervisor, and each VM's disk is a fast copy-on-write "
                     "clone. A bare local path is read from the SLEP host (a container), not the "
                     "hypervisor — to use an image on the hypervisor, name it under “Existing pool volume”."},
            {"key": "network", "label": "Network name", "type": "text", "default": "default"},
            _NET_MODE,
            _HOSTNAME, _BOOT_WAIT, _SSH_USER, _PY_INTERPRETER, _SSH_KEY,
            _SSH_PASSWORD, _ENV,
        ],
    },
    "proxmox": {
        "label": "Proxmox VE",
        "blurb": "Proxmox VMs via the bpg/proxmox provider, cloned from a cloud-init template.",
        "options": [
            _COUNT, _PREFIX,
            {"key": "node", "label": "Proxmox node", "type": "text", "default": "pve"},
            {"key": "template_id", "label": "Clone template VM id", "type": "number", "default": 9000,
             "help": "The VM id of a cloud-init-ready template to clone."},
            {"key": "cores", "label": "Cores", "type": "select", "default": "2", "choices": ["1", "2", "4", "8"]},
            {"key": "memory", "label": "Memory (MB)", "type": "select", "default": "2048",
             "choices": ["1024", "2048", "4096", "8192"]},
            {"key": "disk_size", "label": "Disk (GB)", "type": "number", "default": 20},
            {"key": "datastore", "label": "Datastore", "type": "text", "default": "local-lvm"},
            {"key": "bridge", "label": "Network bridge", "type": "text", "default": "vmbr0"},
            _SSH_USER, _SSH_KEY, _ENV,
        ],
    },
    "gcp": {
        "label": "Google Cloud (GCE)",
        "blurb": "Compute Engine instances. Needs a GCP service-account key (attach a cloud credential: GOOGLE_CREDENTIALS / GOOGLE_APPLICATION_CREDENTIALS) and your project id.",
        "options": [
            _COUNT, _PREFIX,
            {"key": "project", "label": "GCP project id", "type": "text", "default": "my-project"},
            {"key": "region", "label": "Region", "type": "select", "default": "us-central1",
             "choices": ["us-central1", "us-east1", "us-west1", "europe-west1", "europe-west4", "asia-east1", "asia-southeast1"]},
            {"key": "zone", "label": "Zone", "type": "text", "default": "us-central1-a"},
            {"key": "machine_type", "label": "Machine type", "type": "select", "default": "e2-small",
             "choices": ["e2-micro", "e2-small", "e2-medium", "e2-standard-2", "e2-standard-4", "n2-standard-2"]},
            {"key": "image", "label": "Image", "type": "text", "default": "ubuntu-os-cloud/ubuntu-2204-lts"},
            {"key": "disk_size", "label": "Boot disk (GB)", "type": "number", "default": 20},
            _SSH_USER, _SSH_KEY, _ENV,
        ],
    },
    "azure": {
        "label": "Microsoft Azure",
        "blurb": "Linux VMs (with a resource group + network). Needs Azure credentials (attach a cloud credential: ARM_CLIENT_ID/ARM_CLIENT_SECRET/ARM_TENANT_ID/ARM_SUBSCRIPTION_ID). SSH key must be RSA.",
        "options": [
            _COUNT, _PREFIX,
            {"key": "location", "label": "Region", "type": "select", "default": "eastus",
             "choices": ["eastus", "eastus2", "westus2", "westeurope", "northeurope", "uksouth", "southeastasia", "australiaeast"]},
            {"key": "vm_size", "label": "VM size", "type": "select", "default": "Standard_B1s",
             "choices": ["Standard_B1s", "Standard_B2s", "Standard_D2s_v5", "Standard_D4s_v5", "Standard_F2s_v2"]},
            {"key": "ssh_user", "label": "Admin user", "type": "text", "default": "azureuser"},
            {"key": "ssh_public_key", "label": "Deploy SSH public key (RSA — Azure requires it)",
             "type": "textarea", "default": "", "help": "Azure's admin_ssh_key needs an RSA key (ssh-rsa …)."},
            _ENV,
        ],
    },
}


def provider_schema() -> dict:
    """Menus for the console — providers with their option lists (no render fns)."""
    return {p: {"label": v["label"], "blurb": v["blurb"], "options": v["options"]}
            for p, v in PROVIDERS.items()}


def _opt(spec, key, default=""):
    return spec.get(key, default)


def _hcl_inner(s) -> str:
    """Escape a value for embedding inside an HCL double-quoted string (no quotes
    added): backslash, quote, newline, and the ${ / %{ interpolation sigils — so a
    user value can't break out of the string or be treated as an HCL interpolation.
    Also a correctness fix: a legitimate value containing a quote no longer corrupts
    the generated file."""
    s = "" if s is None else str(s)
    return (s.replace("\\", "\\\\").replace('"', '\\"')
             .replace("\n", "\\n").replace("\r", "")
             .replace("${", "$${").replace("%{", "%%{"))


def _hcl(s) -> str:
    """A safe HCL double-quoted string literal (quotes included) for a user value."""
    return f'"{_hcl_inner(s)}"'


def _one_line(s) -> str:
    """First line only, trimmed — for values dropped into hand-built cloud-init YAML
    (a username / an SSH key), so a newline can't inject a top-level cloud-init
    directive (e.g. runcmd)."""
    parts = str(s or "").splitlines()
    return (parts[0].strip() if parts else "")


def _sanitize_pubkey(s) -> str:
    """Normalise an SSH public key to a clean `<type> <base64> [comment]`, stripping
    quotes or junk that a corrupted store can wrap it in — e.g. a key that came back
    as `ssh-ed25519 AAAA... slep-managed"` (a stray trailing quote from an old bug)
    would otherwise bake straight into authorized_keys. Rebuild from the type +
    base64 (the parts SSH actually matches on) plus a de-quoted comment, so the same
    key with and without the junk dedupes to one clean line."""
    k = _one_line(s).strip().strip('"').strip("'").strip()
    parts = k.split()
    if len(parts) < 2:
        return k
    comment = " ".join(parts[2:]).strip().strip('"').strip("'").strip()
    return f"{parts[0]} {parts[1]}" + (f" {comment}" if comment else "")


def _hash_password(password: str) -> str:
    """SHA-512 crypt ($6$) hash of `password` — the format /etc/shadow and `chpasswd -e`
    expect, verified by login exactly as `crypt.crypt(pw, hash) == hash`. Tries the
    stdlib `crypt` module first, then falls back to `openssl passwd -6` (the `crypt`
    module was REMOVED in Python 3.13, and swallowing that would silently ship a VM
    with NO password). Returns '' only if neither is available."""
    if not password:
        return ""
    try:
        import crypt  # removed in 3.13; guarded below
        return crypt.crypt(password, crypt.mksalt(crypt.METHOD_SHA512))
    except Exception:  # noqa: BLE001
        pass
    openssl = shutil.which("openssl")
    if openssl:
        try:
            # -6 = SHA-512; openssl generates its own salt. Feed the password on stdin
            # (never argv) so it can't leak via the process list.
            r = subprocess.run([openssl, "passwd", "-6", "-stdin"], input=password,
                               capture_output=True, text=True, timeout=10)
            out = (r.stdout or "").strip()
            if r.returncode == 0 and out.startswith("$6$"):
                return out
        except Exception:  # noqa: BLE001
            pass
    return ""


def _cloudinit(ssh_user: str, keys: list[str], password: str = "", hashed_password: str = "") -> str:
    # Single-line each value so nothing can inject a top-level cloud-init directive.
    # Also restrict the login name to a Unix-username charset: it's interpolated into a
    # root shell script (useradd/chpasswd/sudoers) on the VM, so a stray shell
    # metacharacter must never reach it even if an upstream validator is bypassed.
    ssh_user = re.sub(r"[^A-Za-z0-9_.-]", "", _one_line(ssh_user)) or "user"
    # Keep the password verbatim (first line only, no strip): a leading/trailing space
    # is a legitimate part of a password, and stripping it would bake a hash that never
    # matches what the operator types. Only a newline (YAML/shell-breaking) is dropped.
    password = str(password or "").split("\n", 1)[0].replace("\r", "")
    # Hash the optional password (SHA-512 crypt) so plaintext never lands in the
    # cloud-init on disk; a pre-hashed one (carried through a regeneration) is used
    # as-is.
    hashed = _one_line(hashed_password)
    if password and not hashed:
        hashed = _hash_password(password)
    clean, seen = [], set()
    for k in keys:
        k = _sanitize_pubkey(k) if k and k.strip() else ""
        if k and k not in seen:
            seen.add(k)
            clean.append(k)

    # 1) Native users: module (the cloud-init way). `- default` keeps the image's
    #    own default account too, so you're never locked out if the named user has
    #    trouble.
    lines = ["#cloud-config", "users:", "  - default", f"  - name: {ssh_user}",
             "    groups: [sudo, wheel]",
             # Don't create a private group named after the user: if the base image
             # already has a GROUP by that name (a stale 'admin' group with no user, a
             # common leftover), useradd fails with "group admin exists" and the account
             # is never created. --no-user-group sidesteps that; sudo comes from the
             # sudo: rule below, not group membership.
             "    no_user_group: true",
             "    sudo: ALL=(ALL) NOPASSWD:ALL",
             "    shell: /bin/bash",
             f"    lock_passwd: {'false' if hashed else 'true'}"]
    if hashed:
        lines.append(f'    hashed_passwd: "{hashed}"')
    lines.append("    ssh_authorized_keys:")
    lines += [f"      - {k}" for k in clean] if clean else ["      []"]
    # Create the sudo groups at the TOP LEVEL first, so the user's `groups:` above always
    # references groups that EXIST. Without this, `groups: [sudo, wheel]` FAILS user
    # creation on a distro that's missing one of them — `wheel` on Ubuntu/Debian, `sudo`
    # on RHEL/Rocky/openSUSE — because useradd errors on an unknown group, so the login
    # account is never created (cloud-init: "1 failure", and neither the named user nor
    # the image default lands). cloud-init processes top-level groups BEFORE users, and
    # creating an already-existing group is a harmless no-op.
    lines.append("groups: [sudo, wheel]")
    # NOTE: deliberately NOT setting `package_update: true`. It runs apt-get update at
    # boot, which piles onto Ubuntu's own unattended-upgrades and holds the dpkg lock —
    # so a playbook's apt task right after apply blocks ("stuck") waiting for the lock.
    # Playbooks refresh the cache themselves (update_cache), so this only caused the race.
    lines.append(f"ssh_pwauth: {'true' if hashed else 'false'}")

    # 2) A setup script (dropped via write_files, run from runcmd) that GUARANTEES,
    #    as root, the login user exists with these keys + passwordless sudo, and an
    #    SSH server is installed and running — even on images that ignore the users:
    #    module or ship sshd off. write_files uses a YAML block scalar and heredocs,
    #    so the (hardcoded, single-lined) keys need no shell escaping. This is what
    #    makes the VM reliably reachable regardless of the base image.
    script = ["#!/bin/sh",
              # --no-user-group (-N) so a pre-existing group of the same name (e.g. a
              # stale 'admin' group in the base image) doesn't make useradd fail with
              # "group <user> exists"; fall back to a plain useradd if -N isn't supported.
              f"id -u {ssh_user} >/dev/null 2>&1 || useradd -m -s /bin/bash -N {ssh_user} 2>/dev/null "
              f"|| useradd -m -s /bin/bash {ssh_user} 2>/dev/null || true",
              f"getent group sudo  >/dev/null 2>&1 && usermod -aG sudo  {ssh_user} 2>/dev/null || true",
              f"getent group wheel >/dev/null 2>&1 && usermod -aG wheel {ssh_user} 2>/dev/null || true",
              f"install -d -m 700 /home/{ssh_user}/.ssh"]
    if clean:
        script.append(f"cat >> /home/{ssh_user}/.ssh/authorized_keys <<'SLEP_EOF'")
        script += clean
        script.append("SLEP_EOF")
        script.append(f"sort -u -o /home/{ssh_user}/.ssh/authorized_keys /home/{ssh_user}/.ssh/authorized_keys 2>/dev/null || true")
    script += [
        f"touch /home/{ssh_user}/.ssh/authorized_keys",
        f"chown -R {ssh_user}:{ssh_user} /home/{ssh_user}/.ssh 2>/dev/null || true",
        f"chmod 700 /home/{ssh_user}/.ssh; chmod 600 /home/{ssh_user}/.ssh/authorized_keys",
        f"printf '%s\\n' '{ssh_user} ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/90-slep-{ssh_user}",
        f"chmod 440 /etc/sudoers.d/90-slep-{ssh_user}",
        # BEFORE the package installs below: see _PY_LINK.
        _PY_LINK,
        # install + start an SSH server (apt → dnf → zypper → yum), cross-distro,
        # best-effort. zypper was missing, so on an openSUSE image every install
        # below silently did nothing -- and openSUSE Leap is in SLEP's own catalog.
        # SUSE splits the package: openssh-server on Leap 15.4+, openssh before it.
        "command -v sshd >/dev/null 2>&1 || { command -v apt-get >/dev/null 2>&1 && apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y openssh-server; } || { command -v dnf >/dev/null 2>&1 && dnf install -y openssh-server; } || { command -v zypper >/dev/null 2>&1 && { zypper --non-interactive install -y openssh-server || zypper --non-interactive install -y openssh; }; } || { command -v yum >/dev/null 2>&1 && yum install -y openssh-server; } || true",
        "systemctl enable --now ssh 2>/dev/null || systemctl enable --now sshd 2>/dev/null || true",
        # Install qemu-guest-agent too (best-effort, cross-distro) — it's useful for
        # host<->guest integration and lets `virsh domifaddr --source agent` report the
        # IP. NOTE: we deliberately do NOT set qemu_agent=true on the domain: with that
        # flag the libvirt provider reads the address ONLY from the agent (not the DHCP
        # lease), which fails at first boot before the agent is up. The agent is a
        # convenience here, not the address source.
        "command -v qemu-ga >/dev/null 2>&1 || { command -v apt-get >/dev/null 2>&1 && DEBIAN_FRONTEND=noninteractive apt-get install -y qemu-guest-agent; } || { command -v dnf >/dev/null 2>&1 && dnf install -y qemu-guest-agent; } || { command -v zypper >/dev/null 2>&1 && zypper --non-interactive install -y qemu-guest-agent; } || { command -v yum >/dev/null 2>&1 && yum install -y qemu-guest-agent; } || true",
        "systemctl enable --now qemu-guest-agent 2>/dev/null || systemctl enable --now qemu-ga 2>/dev/null || true",
        # A Python new enough for Ansible's own modules. openSUSE Leap ships
        # /usr/bin/python3 = 3.6, and every module dies on it at
        #   SyntaxError: future feature annotations is not defined
        # because ansible-core's module preamble is `from __future__ import
        # annotations`, which needs 3.7+. The result is a VM that SLEP builds,
        # reaches over SSH and then cannot configure at all -- a host that is
        # "ok=0 failed=1" before a single task of the operator's play has run.
        #
        # Installed ALONGSIDE, never over the top: /usr/bin/python3 is not
        # repointed, because cloud-init is itself executing on it right now and
        # Leap's system tooling expects it. Ansible's interpreter discovery
        # prefers a specific version when one is present -- on the run that
        # exposed this it found python3.14 on Arch, 3.12 on Ubuntu and 3.9 on
        # Rocky, and fell back to bare python3 only on SUSE, where no versioned
        # interpreter existed to find.
        #
        # Newest first, stopping at the first that installs, so this keeps
        # working across Leap releases as the package name moves on. zypper-only:
        # these names do not exist elsewhere, and the other images already ship a
        # modern interpreter.
        # `>/dev/null 2>&1` USED TO HIDE THIS ENTIRELY, and this is the one step
        # whose failure breaks every later Ansible run on the VM. It did fail in
        # the field -- two Leap VMs came up with python3-sysible pointing at 3.6
        # -- and nothing anywhere recorded why. The output now goes to the
        # cloud-init log and to a file the readiness check can read.
        #
        # `-y` is gone: --non-interactive already answers every prompt, so -y
        # added nothing and a zypper that rejects it fails the whole install.
        "if command -v zypper >/dev/null 2>&1 && ! command -v python3.11 >/dev/null 2>&1 && ! command -v python3.12 >/dev/null 2>&1 && ! command -v python3.13 >/dev/null 2>&1; then _l=/var/log/sysible-python.log; zypper --non-interactive --gpg-auto-import-keys refresh >>$_l 2>&1 || echo \"sysible: refresh failed\" >>$_l; for _try in 1 2 3; do for _p in python313 python312 python311; do echo \"sysible: attempt $_try: zypper install $_p\" >>$_l; if zypper --non-interactive install \"$_p\" >>$_l 2>&1; then echo \"sysible: installed $_p\" >>$_l; break 2; fi; done; echo \"sysible: attempt $_try installed nothing; waiting for network/repos\" >>$_l; zypper lr -u >>$_l 2>&1 || echo \"sysible: no repositories configured\" >>$_l; sleep 10; zypper --non-interactive --gpg-auto-import-keys refresh >>$_l 2>&1 || true; done; fi || true",
        # ONE PREDICTABLE PATH ON EVERY VM, whatever it turned out to have.
        #
        # Asked as "what about installing a specific version of python on all
        # VMs". A specific VERSION cannot be installed uniformly: Arch has no
        # python3.11 package (it ships 3.14), Ubuntu noble needs a PPA for
        # anything but 3.12, Rocky 9 has it in AppStream, Leap calls it
        # python311. Four images, four answers, and a field that has to be
        # filled in differently for each.
        #
        # A specific PATH can. Newest first, down to plain python3 so the link
        # always exists -- on Arch it lands on 3.14, Ubuntu 3.12, Rocky 3.9, and
        # on Leap whichever the loop above installed. Set the group's "Python for
        # Ansible" to /usr/local/bin/python3-sysible and it is correct on all of
        # them, which is what asking for one version was really after.
        #
        # The loop stops at the first package that installs, so what it leaves
        # behind is whatever that Leap release happened to carry -- 3.13 on one
        # image, 3.11 on another. An operator filling in the group's "Python for
        # Ansible" field then has to GUESS which, and guessing wrong fails
        # identically to having no modern python at all:
        #
        #     The module interpreter '/usr/bin/python3.11' was not found
        #
        # on a VM that had 3.13 all along. That was reported, after the first
        # report had already been chased to the end. A stable name removes the
        # guess: point the field at /usr/local/bin/python3-sysible and it is
        # right on every Leap image, now and later.
        #
        # /usr/local/bin, never /usr/bin/python3: the system python on SUSE is
        # 3.6 and zypper runs on it, so repointing it would break the package
        # manager of every VM this platform builds.
        # THE LINK IS ONLY MADE IF THE INTERPRETER CAN ACTUALLY RUN A MODULE.
        #
        # It used to fall through to plain /usr/bin/python3 and link whatever was
        # there. On Leap that is 3.6, so when the install above failed the link
        # was created pointing at the exact interpreter it exists to avoid --
        # a name that looks right, resolving to one that cannot parse a module.
        # Reported from the field: suse-lab-1 and -2 failed on
        # "SyntaxError: future feature annotations is not defined" WITH the
        # variable correctly set to this path.
        #
        # So ask the interpreter its own version instead of trusting the
        # filename, and make no link at all when none qualifies. A missing link
        # fails as "The module interpreter ... was not found", which is true,
        # names the file, and already has its own help text in the run log --
        # instead of a SyntaxError that reads like the playbook's fault.
        #
        # 3.9 is ansible-core 2.21's floor (keydist.interpreter_floor reads the
        # same number off the installed ansible). 3.7 would merely parse.
        _PY_LINK,
        _PY_LINK_CHECK,
        # Map 127.0.1.1 to whatever hostname the VM actually booted with (set per-VM
        # via the cloud-init meta-data local-hostname, e.g. 'sysible') so sudo and
        # name resolution don't warn about an unresolvable host. Uses the runtime
        # hostname, so it's correct for every VM without baking a name into the
        # shared cloud-init.
        "_hn=\"$(hostname 2>/dev/null || cat /etc/hostname 2>/dev/null)\"",
        "if [ -n \"$_hn\" ] && ! grep -qE \"^127\\.0\\.1\\.1[[:space:]]+$_hn( |\\$)\" /etc/hosts 2>/dev/null; then echo \"127.0.1.1 $_hn\" >> /etc/hosts; fi",
    ]
    if hashed:
        # Set the password and turn password auth ON in sshd (cloud images usually
        # disable it in a drop-in), then reload.
        script += [
            f"echo '{ssh_user}:{hashed}' | chpasswd -e 2>/dev/null || true",
            "sed -ri 's/^#?\\s*PasswordAuthentication.*/PasswordAuthentication yes/' /etc/ssh/sshd_config 2>/dev/null || true",
            "for f in /etc/ssh/sshd_config.d/*.conf; do [ -e \"$f\" ] && sed -ri 's/^#?\\s*PasswordAuthentication.*/PasswordAuthentication yes/' \"$f\"; done 2>/dev/null || true",
            "systemctl reload ssh 2>/dev/null || systemctl reload sshd 2>/dev/null || systemctl restart ssh 2>/dev/null || systemctl restart sshd 2>/dev/null || true",
        ]
    lines.append("write_files:")
    lines.append("  - path: /run/slep-setup.sh")
    lines.append("    permissions: '0755'")
    lines.append("    content: |")
    lines += [f"      {ln}" for ln in script]
    lines += ["runcmd:", "  - [ sh, /run/slep-setup.sh ]"]
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------- renderers
def _render_aws(spec, keys):
    ssh_user = _opt(spec, "ssh_user", "ubuntu")
    main = f'''terraform {{
  required_providers {{
    aws = {{ source = "hashicorp/aws", version = "~> 5.0" }}
  }}
}}

provider "aws" {{
  region = var.region
}}

resource "aws_instance" "vm" {{
  count         = var.vm_count
  ami           = var.ami
  instance_type = var.instance_type
  user_data     = file("${{path.module}}/cloudinit.cfg")
  # cloud-init (user_data) only runs on an instance's FIRST boot, and AWS keeps a
  # stable per-instance id — so editing the account/password and re-applying would
  # otherwise update the attribute but never re-run it on the running box (the same
  # trap the libvirt instance-id hash avoids). Replace the instance when the
  # cloud-init changes so the new account is actually applied.
  user_data_replace_on_change = true

  root_block_device {{
    volume_size = var.disk_size
  }}
  tags = {{
    Name        = "${{var.name_prefix}}-${{count.index + 1}}"
    Environment = var.environment
    ManagedBy   = "SLEP"
  }}
}}
'''
    variables = _vars({
        "region": ("string", spec.get("region", "us-east-1")),
        "instance_type": ("string", spec.get("instance_type", "t3.micro")),
        "ami": ("string", spec.get("ami", "")),
        "disk_size": ("number", spec.get("disk_size", 20)),
        "vm_count": ("number", spec.get("count", 1)),
        "name_prefix": ("string", spec.get("name_prefix", "app")),
        "environment": ("string", spec.get("environment", "production")),
    })
    outputs = _outputs("aws_instance.vm", "public_ip", ssh_user)
    return {"main.tf": main, "variables.tf": variables, "outputs.tf": outputs,
            "cloudinit.cfg": _cloudinit(ssh_user, keys, _opt(spec, "ssh_password", ""))}


def _render_digitalocean(spec, keys):
    ssh_user = _opt(spec, "ssh_user", "root")
    main = f'''terraform {{
  required_providers {{
    digitalocean = {{ source = "digitalocean/digitalocean", version = "~> 2.0" }}
  }}
}}

provider "digitalocean" {{}}  # token via DIGITALOCEAN_TOKEN (attach a cloud credential)

resource "digitalocean_droplet" "vm" {{
  count     = var.vm_count
  name      = "${{var.name_prefix}}-${{count.index + 1}}"
  region    = var.region
  size      = var.size
  image     = var.image
  # user_data is force-new on digitalocean_droplet, so editing the account/password
  # and re-applying recreates the droplet — cloud-init runs fresh and applies it.
  user_data = file("${{path.module}}/cloudinit.cfg")
  tags      = [var.environment, "slep"]
}}
'''
    variables = _vars({
        "region": ("string", spec.get("region", "nyc3")),
        "size": ("string", spec.get("size", "s-1vcpu-1gb")),
        "image": ("string", spec.get("image", "ubuntu-22-04-x64")),
        "vm_count": ("number", spec.get("count", 1)),
        "name_prefix": ("string", spec.get("name_prefix", "app")),
        "environment": ("string", spec.get("environment", "production")),
    })
    outputs = _outputs("digitalocean_droplet.vm", "ipv4_address", ssh_user)
    return {"main.tf": main, "variables.tf": variables, "outputs.tf": outputs,
            "cloudinit.cfg": _cloudinit(ssh_user, keys, _opt(spec, "ssh_password", ""))}


def _slug(name: str, fallback: str = "g") -> str:
    """A libvirt/Terraform-safe resource-name suffix from a group name: lowercase, only
    [a-z0-9_], never empty. Used to name each VM group's resources uniquely."""
    s = re.sub(r"[^a-z0-9_]", "_", _one_line(str(name or "")).strip().lower()).strip("_")
    s = re.sub(r"_+", "_", s)
    return s or fallback


def _hostslug(name: str, fallback: str = "vm") -> str:
    """A DNS/hostname-safe label from a group name: lowercase, only [a-z0-9-], no
    leading/trailing/duplicate hyphens, never empty. Used for the VM's libvirt DOMAIN
    name and OS hostname — the user-visible name — unlike _slug (underscores, for HCL
    resource identifiers). Hostnames may not contain underscores, so keep these hyphenated."""
    s = re.sub(r"[^a-z0-9-]", "-", _one_line(str(name or "")).strip().lower()).strip("-")
    s = re.sub(r"-+", "-", s)
    return s or fallback


# NoCloud network-config: force DHCP on the VM's primary NIC for EVERY image. Debian/
# Ubuntu cloud images bring the NIC up via cloud-init's IMPLICIT fallback, but RHEL-
# family images (Rocky / Alma / CentOS Stream GenericCloud) often DON'T — so their NIC
# stays down, no DHCP request goes out, the provider never sees a lease, and the apply
# fails with "couldn't retrieve IP address of domain" while Ubuntu/Debian on the SAME
# network + cloud-init succeed. Supplying an explicit network-config removes the
# guesswork. Version-2 with a glob match covers any ethernet name (eth0 / ens3 /
# enp1s0 …), so it's image- and naming-independent; modern cloud-init (Rocky/Alma 9,
# Debian 12, Ubuntu 22.04+) renders it to the distro's own network stack.
_NETWORK_CONFIG = (
    "version: 2\n"
    "ethernets:\n"
    "  sysible0:\n"
    "    match:\n"
    '      name: "e*"\n'
    "    dhcp4: true\n"
)

# ...BUT ONLY FOR THE IMAGES THAT NEED IT.
#
# Supplying this to every image was wrong, and HOW it was wrong is the point.
# cloud-init renders version-2 network config through Netplan, networkd or
# NetworkManager and nothing else. Debian and Ubuntu have Netplan; RHEL-family
# images render it through their own stack. Arch ships no Netplan, and the
# openSUSE cloud image has shipped with neither wicked nor NetworkManager -- so
# on those two this file renders to NOTHING.
#
# That alone would be harmless. The fault is the second half: with NO
# network-config supplied, cloud-init falls back to issuing DHCP on the first
# interface by itself -- and that fallback is what was bringing those images up.
# A config they cannot render SUPPRESSES the fallback that was working. The file
# added to fix Rocky is what took Arch and openSUSE out.
#
# Observed on a real host: four domains running, two leases.
#     arch-1   running   (no lease)      suse-1   running   (no lease)
#     ubuntu-1 running   192.168.122.55  rocky-1  running   192.168.122.179
#
# So give it to the family that provably needs it and provably renders it, and
# leave every other image on the fallback it was already succeeding with.
# Guessing WIDER is not the safe direction here -- guessing wider is the bug.
_RHEL_IMAGE_RE = re.compile(
    r"rocky|alma|centos|rhel|red[-_ ]?hat|oracle[-_ ]?linux|\bol-?[89]\b", re.I)


def rhel_family_image(*hints) -> bool:
    """Whether an image is RHEL-family, from its URL or its pool volume name.

    Keyed on the image rather than a distro field because the image is what a
    generated main.tf actually carries -- `source = ".../Rocky-9-...qcow2"`, or
    `base_volume_name = "rocky9.qcow2"` -- so an existing project can be repaired
    without asking anyone what it was built from."""
    return any(_RHEL_IMAGE_RE.search(h or "") for h in hints)


# Images KNOWN to be unable to render a version-2 network-config, and therefore
# known to be harmed by being given one. Arch ships no Netplan; the openSUSE cloud
# image has shipped with neither wicked nor NetworkManager, leaving cloud-init's
# network module nothing to render through.
_CANNOT_RENDER_V2_RE = re.compile(r"arch[-_ ]?linux|archlinux|manjaro|opensuse|suse|sles",
                                  re.I)


def cannot_render_v2_network_config(*hints) -> bool:
    """Whether an image is KNOWN to be unable to render a version-2 config.

    Deliberately a positive list, not "anything I don't recognise". An unknown
    image gets left exactly as it is, both ways: this whole fault came from
    acting on an absence of knowledge -- handing the file to every image because
    nothing said not to -- and stripping it from every image nothing vouches for
    is the same mistake pointed the other way.

    It matters because removing the line changes the cloud-init ISO, and the
    domain is `replace_triggered_by` that ISO. Getting this wrong DESTROYS AND
    REBUILDS a VM that is up and working."""
    return any(_CANNOT_RENDER_V2_RE.search(h or "") for h in hints)


def _net_cfg_line(*image_hints) -> str:
    """The cloudinit disk's network_config line, or nothing at all."""
    if not rhel_family_image(*image_hints):
        return ""
    return ('  network_config = file("${path.module}/network-config.cfg")'
            '  # sysible:rhel-family\n')


def _libvirt_agent_block(spec) -> str:
    """The domain's qemu_agent line — ONLY when the operator chose a bridged network.

    On a libvirt NAT network the provider reads each VM's IP from libvirt's DHCP lease
    (wait_for_lease); it must NOT set qemu_agent there, because with that flag the
    provider reads the address from the guest agent ALONE and times out at first boot
    before the agent is up (that's the regression that broke the lease path). On a
    BRIDGED network libvirt has no lease to read, so the guest agent (installed by
    cloud-init) is the only way to learn the IP — there we set qemu_agent = true. The
    trailing marker lets migrate_libvirt_main_tf tell an intentional bridge agent line
    from the accidental one an earlier release baked in on every network."""
    if _opt(spec, "net_mode", "nat") == "bridge":
        return ("  qemu_agent = true  # sysible:net_mode=bridge — read the VM IP from the "
                "QEMU guest agent (a bridged network has no libvirt DHCP lease)\n")
    return ""


def _boot_wait_minutes(spec) -> int:
    """Minutes to allow for a new VM's first boot, clamped to something sane.

    One number read in one place, because the two renderers must not drift: a
    project whose groups wait fifteen minutes while its single VM waits five
    would fail in exactly the confusing half-way manner this exists to stop.
    """
    try:
        n = int(str(_opt(spec, "boot_wait", 15)).strip() or 15)
    except (TypeError, ValueError):
        n = 15
    return max(5, min(n, 120))


def _render_libvirt(spec, keys):
    # Heterogeneous VM groups (e.g. Ubuntu + Arch in one apply): when `groups` is given,
    # generate a resource set per group. Opt-in — the single-image path below is untouched.
    groups = spec.get("groups")
    if isinstance(groups, list) and groups:
        return _render_libvirt_groups(spec, keys, groups)
    ssh_user = _opt(spec, "ssh_user", "ubuntu")
    agent_block = _libvirt_agent_block(spec)
    boot_wait = _boot_wait_minutes(spec)
    base_volume = _one_line(_opt(spec, "base_volume", "")).strip()
    # Storage: either clone each VM disk from an image ALREADY in the pool (no
    # download/upload — the fast path when the image is on the hypervisor), or pull
    # a base image into a shared volume once and CoW-clone from that.
    if base_volume:
        storage = ('# Clone each VM disk from an image already in the pool — nothing is downloaded\n'
                   '# or uploaded; the base image lives on the hypervisor.\n'
                   'resource "libvirt_volume" "disk" {\n'
                   '  count            = var.vm_count\n'
                   '  name             = "${var.name_prefix}-${count.index + 1}.qcow2"\n'
                   '  pool             = var.pool\n'
                   '  base_volume_name = var.base_volume\n'
                   '  base_volume_pool = var.pool\n'
                   '  format           = "qcow2"\n'
                   '  # Grow the copy-on-write clone to the requested size. Cloud images ship a\n'
                   '  # tiny (~2GB) root, so without this a VM fills up on the first apt update\n'
                   '  # ("No space left on device"); cloud-init growpart expands the filesystem\n'
                   '  # to fill this on first boot.\n'
                   '  size             = var.disk_size * 1073741824\n'
                   '}')
    else:
        storage = ('# Base image pulled into the pool ONCE and shared; per-VM disks are fast\n'
                   '# copy-on-write clones (base_volume_id) — only the first apply downloads it.\n'
                   'resource "libvirt_volume" "base" {\n'
                   '  name   = "${var.name_prefix}-base.qcow2"\n'
                   '  pool   = var.pool\n'
                   '  source = var.base_image\n'
                   '  format = "qcow2"\n'
                   '}\n\n'
                   'resource "libvirt_volume" "disk" {\n'
                   '  count          = var.vm_count\n'
                   '  name           = "${var.name_prefix}-${count.index + 1}.qcow2"\n'
                   '  pool           = var.pool\n'
                   '  base_volume_id = libvirt_volume.base.id\n'
                   '  format         = "qcow2"\n'
                   '  # Grow the CoW clone past the cloud image\'s tiny root (see above).\n'
                   '  size           = var.disk_size * 1073741824\n'
                   '}')
    # Only RHEL-family images get an explicit network-config. Every other image
    # keeps cloud-init's own DHCP fallback, which is what was already bringing
    # them up -- and which supplying an unrenderable config silently suppresses.
    net_cfg = _net_cfg_line(spec.get("base_image", ""), base_volume)
    # Pin to the 0.7.x line. dmacvicar/libvirt 0.9.x is a terraform-plugin-framework
    # rewrite that changed the HCL surface (nested blocks like disk/network_interface/
    # console became nested *attributes*, `cloudinit` moved, `type`/`meta_data` became
    # required) — so the block syntax this file emits is rejected by 0.9.x. A bare
    # "~> 0.7" allows any 0.x < 1.0 (it would resolve to 0.9.x); "~> 0.7.0" locks to
    # 0.7.z, which matches the resource model generated below.
    main = f'''terraform {{
  required_providers {{
    libvirt = {{ source = "dmacvicar/libvirt", version = "~> 0.7.0" }}
  }}
}}

provider "libvirt" {{
  uri = var.uri
}}

resource "libvirt_cloudinit_disk" "ci" {{
  count     = var.vm_count
  name      = "${{var.name_prefix}}-${{count.index + 1}}-ci.iso"
  pool      = var.pool
  user_data = file("${{path.module}}/cloudinit.cfg")
{net_cfg}  # Per-VM hostname via NoCloud meta-data (the shared user_data can't differ per
  # VM). One VM gets the bare base name; several get it suffixed so they stay
  # unique. The instance-id is per-VM AND carries a hash of the cloud-init: cloud-init
  # only re-runs the per-boot user/password/key setup when the instance-id changes, so
  # tying it to filemd5(cloudinit.cfg) means editing the account (e.g. a new password)
  # and re-applying forces cloud-init to apply it — a fixed instance-id would make
  # cloud-init treat the machine as "already configured" and silently skip the change.
  meta_data = "instance-id: ${{var.name_prefix}}-${{count.index + 1}}-${{substr(filemd5("${{path.module}}/cloudinit.cfg"), 0, 10)}}\\nlocal-hostname: ${{var.hostname}}-${{count.index + 1}}\\n"
}}

{storage}

resource "libvirt_domain" "vm" {{
  count     = var.vm_count
  name      = "${{var.name_prefix}}-${{count.index + 1}}"
  memory    = var.memory
  vcpu      = var.vcpu
  # Pass the host CPU through. RHEL-family guests (Rocky/Alma 9+) REQUIRE an
  # x86-64-v2 CPU — on the default emulated QEMU CPU (x86-64-v1) their glibc aborts
  # ("Fatal glibc error: CPU does not support x86-64-v2") and init panics instantly,
  # while Debian/Ubuntu still run on v1. host-passthrough exposes the host's real
  # CPU (v2+), so every distro boots; it also gives near-native performance.
  cpu {{
    mode = "host-passthrough"
  }}
  cloudinit = libvirt_cloudinit_disk.ci[count.index].id
{agent_block}  disk {{ volume_id = libvirt_volume.disk[count.index].id }}
  network_interface {{
    network_name   = var.network
    wait_for_lease = true
  }}
  console {{
    type        = "pty"
    target_type = "serial"
    target_port = "0"
  }}

  # cloud-init only re-reads the account/password/keys at BOOT. Updating the domain to
  # point at a rebuilt cloud-init ISO does not power-cycle it, so without this the new
  # config would sit unused until a manual reboot. replace_triggered_by rebuilds the
  # domain (a fresh boot) whenever the cloud-init ISO changes — i.e. whenever you edit
  # the account and re-apply — so the change actually lands. The disk is a separate
  # resource and is NOT replaced, so the machine's data survives; only the per-instance
  # cloud-init re-runs (new instance-id). This mirrors AWS user_data_replace_on_change.
  lifecycle {{
    replace_triggered_by = [libvirt_cloudinit_disk.ci[count.index].id]
  }}
  # The lease wait's deadline. See _BOOT_WAIT above: the provider's own default
  # is five minutes for define + start + boot + cloud-init + DHCP combined.
  timeouts {{
    create = "{boot_wait}m"
  }}
}}
'''
    variables = _vars({
        "uri": ("string", spec.get("uri", "qemu:///system")),
        "memory": ("number", int(spec.get("memory", 2048))),
        "vcpu": ("number", int(spec.get("vcpu", 2))),
        "pool": ("string", spec.get("pool", "default")),
        "base_image": ("string", artifact_cache_url(spec.get("base_image", ""))),
        "base_volume": ("string", base_volume),
        "disk_size": ("number", int(spec.get("disk_size", 20))),   # GB; grows the CoW clone
        "network": ("string", spec.get("network", "default")),
        # THE MACHINE'S ONE NAME. Defaults to the name prefix, because that is
        # what everything else calls it: the libvirt domain, the disk, the ISO,
        # the sysible_hosts output and therefore the inventory and the
        # Controller are all "<name_prefix>-<n>". A separate constant default
        # ("sysible") meant every VM of every project booted answering to the
        # same name, enrolled under it, and collided in the Controller's host
        # list -- reported as two hosts called "sysible" where one "app-1" was
        # expected.
        "hostname": ("string", _one_line(str(spec.get("hostname") or "")).strip()
                     or spec.get("name_prefix", "app")),
        "vm_count": ("number", spec.get("count", 1)),
        "name_prefix": ("string", spec.get("name_prefix", "app")),
        "environment": ("string", spec.get("environment", "production")),
    })
    # libvirt exposes the DHCP address at network_interface.0.addresses.0
    outputs = f'''output "sysible_hosts" {{
  value = [ for i, d in libvirt_domain.vm : {{
    name = "${{var.name_prefix}}-${{i + 1}}"
    ip   = try(d.network_interface[0].addresses[0], "")
    user = {_hcl(ssh_user)}
  }} ]
}}
'''
    return {"main.tf": main, "variables.tf": variables, "outputs.tf": outputs,
            "network-config.cfg": _NETWORK_CONFIG,
            "cloudinit.cfg": _cloudinit(ssh_user, keys, _opt(spec, "ssh_password", ""))}


def _render_libvirt_groups(spec, keys, groups):
    """Generate libvirt HCL for MULTIPLE VM groups in one project (e.g. an Ubuntu group
    and an Arch group), so a single apply builds heterogeneous machines. Each group has
    its own image, count, memory, vCPUs and disk size; per-group values are emitted as
    HCL literals (the shared uri/pool/network stay variables). The group name is the VM's
    hostname — there is no separate name-prefix/hostname in groups mode. All
    groups share ONE cloud-init (same login account/keys). `sysible_hosts` concatenates
    every group so enrollment/inventory see all VMs. Resource names are suffixed by a
    slug of the group name so they never collide."""
    ssh_user = _opt(spec, "ssh_user", "ubuntu")
    boot_wait = _boot_wait_minutes(spec)
    agent_block = _libvirt_agent_block(spec)
    blocks, host_lists, seen = [], [], set()
    for i, g in enumerate(groups):
        slug = _slug(g.get("name"), f"g{i + 1}")
        while slug in seen:                        # keep slugs unique even if names clash
            slug += f"_{i + 1}"
        seen.add(slug)
        # The VM name, hostname, disk and ISO files are ALL derived from the GROUP NAME
        # (hostname-safe slug), so the group name IS the hostname — there is no separate
        # global "name prefix" / "hostname" in groups mode.
        hostslug = _hostslug(g.get("name"), f"vm{i + 1}")
        # A count of 0 means BUILD NONE OF THIS GROUP, and the group keeps its
        # image, memory and disk settings for when it is turned back on. This
        # used to be max(1, ...): the form took the 0, the generator silently
        # built one anyway, and the only way to leave a distro out was to delete
        # the group and retype it later.
        #
        # Blank or missing still means 1 -- that is "not set", not "none".
        raw = g.get("count", 1)
        n = 1 if raw is None or str(raw).strip() == "" else max(0, int(raw))
        # Skipped AFTER the slug bookkeeping above, deliberately: slugs must not
        # shift when a group is zeroed, or the groups either side of it get
        # renamed and terraform destroys and rebuilds machines that did not
        # change.
        if n == 0:
            continue
        mem = int(g.get("memory", 2048) or 2048)
        vcpu = int(g.get("vcpu", 2) or 2)
        disk_gb = int(g.get("disk_size", 20) or 20)
        base_volume = _one_line(g.get("base_volume", "")).strip()
        base_image = artifact_cache_url(
            _one_line(g.get("base_image", "")).strip())
        # Per-VM disk: clone an existing pool volume, or a base volume pulled from a URL.
        if base_volume:
            disk_res = (f'resource "libvirt_volume" "disk_{slug}" {{\n'
                        f'  count            = {n}\n'
                        f'  name             = "{hostslug}-${{count.index + 1}}.qcow2"\n'
                        f'  pool             = var.pool\n'
                        f'  base_volume_name = {_hcl(base_volume)}\n'
                        f'  base_volume_pool = var.pool\n'
                        f'  format           = "qcow2"\n'
                        f'  size             = {disk_gb} * 1073741824\n}}')
        else:
            disk_res = (f'resource "libvirt_volume" "base_{slug}" {{\n'
                        f'  name   = "{hostslug}-base.qcow2"\n'
                        f'  pool   = var.pool\n'
                        f'  source = {_hcl(base_image)}\n'
                        f'  format = "qcow2"\n}}\n\n'
                        f'resource "libvirt_volume" "disk_{slug}" {{\n'
                        f'  count          = {n}\n'
                        f'  name           = "{hostslug}-${{count.index + 1}}.qcow2"\n'
                        f'  pool           = var.pool\n'
                        f'  base_volume_id = libvirt_volume.base_{slug}.id\n'
                        f'  format         = "qcow2"\n'
                        f'  size           = {disk_gb} * 1073741824\n}}')
        blocks.append(
            f'# ---- group: {slug} ({n} VM(s), {mem}MB, {vcpu} vCPU, {disk_gb}GB) ----\n'
            f'{disk_res}\n\n'
            f'resource "libvirt_cloudinit_disk" "ci_{slug}" {{\n'
            f'  count     = {n}\n'
            f'  name      = "{hostslug}-${{count.index + 1}}-ci.iso"\n'
            f'  pool      = var.pool\n'
            f'  user_data = file("${{path.module}}/cloudinit.cfg")\n'
            f'{_net_cfg_line(base_image, base_volume)}'
            f'  meta_data = "instance-id: {hostslug}-${{count.index + 1}}'
            f'-${{substr(filemd5("${{path.module}}/cloudinit.cfg"), 0, 10)}}\\n'
            f'local-hostname: {hostslug}-${{count.index + 1}}\\n"\n}}\n\n'
            f'resource "libvirt_domain" "vm_{slug}" {{\n'
            f'  count     = {n}\n'
            f'  name      = "{hostslug}-${{count.index + 1}}"\n'
            f'  memory    = {mem}\n'
            f'  vcpu      = {vcpu}\n'
            f'  cpu {{ mode = "host-passthrough" }}  # RHEL-family (Rocky/Alma 9+) need x86-64-v2; the default emulated CPU is v1 and panics their glibc\n'
            f'  cloudinit = libvirt_cloudinit_disk.ci_{slug}[count.index].id\n'
            f'{agent_block}'
            f'  disk {{ volume_id = libvirt_volume.disk_{slug}[count.index].id }}\n'
            f'  network_interface {{\n    network_name   = var.network\n    wait_for_lease = true\n  }}\n'
            f'  console {{\n    type        = "pty"\n    target_type = "serial"\n    target_port = "0"\n  }}\n'
            f'  lifecycle {{\n    replace_triggered_by = [libvirt_cloudinit_disk.ci_{slug}[count.index].id]\n  }}\n'
            f'  timeouts {{\n    create = "{boot_wait}m"  # the lease wait deadline; the provider default is 5m\n  }}\n}}')
        host_lists.append(
            f'[ for i, d in libvirt_domain.vm_{slug} : {{\n'
            f'    name = "{hostslug}-${{i + 1}}"\n'
            f'    ip   = try(d.network_interface[0].addresses[0], "")\n'
            f'    user = {_hcl(ssh_user)}\n  }} ]')

    # Nothing to build. Generating it anyway yields a config with no resources
    # and `concat()` with no arguments, which is not valid HCL -- terraform would
    # fail at init with a parse error instead of saying what the operator did.
    if not blocks:
        raise ValueError(
            "every group is set to build 0 VMs, so there is nothing to create — "
            "set at least one group's count to 1 or more")
    main = ('terraform {\n  required_providers {\n'
            '    libvirt = { source = "dmacvicar/libvirt", version = "~> 0.7.0" }\n  }\n}\n\n'
            'provider "libvirt" {\n  uri = var.uri\n}\n\n'
            + "\n\n".join(blocks) + "\n")
    variables = _vars({
        "uri": ("string", spec.get("uri", "qemu:///system")),
        "pool": ("string", spec.get("pool", "default")),
        "network": ("string", spec.get("network", "default")),
        "environment": ("string", spec.get("environment", "production")),
    })
    outputs = ('output "sysible_hosts" {\n  value = concat(\n    '
               + ",\n    ".join(host_lists) + "\n  )\n}\n")
    return {"main.tf": main, "variables.tf": variables, "outputs.tf": outputs,
            "network-config.cfg": _NETWORK_CONFIG,
            "cloudinit.cfg": _cloudinit(ssh_user, keys, _opt(spec, "ssh_password", ""))}


def _image_hints_for(text: str, variables_text: str, slug: str) -> tuple:
    """What image a cloud-init disk belongs to, read out of the generated HCL.

    Groups mode names everything after the group: `ci_web` sits beside
    `base_web` (a URL) or `disk_web` (a pool volume), so the image is in the same
    file. The single-image layout keeps its image in variables.tf instead, which
    is why that text is passed in rather than guessed at."""
    if not slug:
        return tuple(
            m.group(1) for m in re.finditer(
                r'variable\s+"(?:base_image|base_volume)"\s*\{[^}]*?default\s*=\s*"([^"]*)"',
                variables_text or "", re.S))
    hints = []
    for pat in (r'resource\s+"libvirt_volume"\s+"base_%s"\s*\{[^}]*?source\s*=\s*"([^"]*)"',
                r'resource\s+"libvirt_volume"\s+"disk_%s"\s*\{[^}]*?base_volume_name\s*=\s*"([^"]*)"'):
        m = re.search(pat % re.escape(slug), text, re.S)
        if m:
            hints.append(m.group(1))
    return tuple(hints)


_NET_CFG_LINE_RE = re.compile(
    r'[ \t]*network_config\s*=\s*file\("\$\{path\.module\}/network-config\.cfg"\)'
    r'(?:[ \t]*#[^\n]*)?\n')
_USER_DATA_RE = re.compile(
    r'([ \t]*user_data = file\("\$\{path\.module\}/cloudinit\.cfg"\)\n)')


def _apply_network_config_per_image(text: str, variables_text: str = ""):
    """Add or remove the network-config line on each cloud-init disk, by image.

    Returns (text, added, removed) where the two lists name the resources, so the
    apply log can say which VMs changed rather than announcing a repair in the
    abstract."""
    added, removed = [], []
    blocks = re.split(r'(?=resource "libvirt_cloudinit_disk")', text)
    for i, blk in enumerate(blocks):
        m = re.match(r'resource "libvirt_cloudinit_disk" "(\w+)"', blk)
        if not m:
            continue
        res = m.group(1)
        slug = res[3:] if res.startswith("ci_") else ""
        wants = rhel_family_image(*_image_hints_for(text, variables_text, slug))
        has = bool(_NET_CFG_LINE_RE.search(blk))
        if wants and not has:
            new_blk = _USER_DATA_RE.sub(
                r'\1  network_config = file("${path.module}/network-config.cfg")'
                '  # sysible:rhel-family\n', blk, count=1)
            if new_blk != blk:
                blocks[i] = new_blk
                added.append(res)
        elif has and cannot_render_v2_network_config(
                *_image_hints_for(text, variables_text, slug)):
            # Only where it cannot be rendered. An image that renders it fine is
            # left exactly as it is: stripping the line would change the
            # cloud-init ISO and the domain is replace_triggered_by that ISO, so
            # a working VM would be destroyed and rebuilt to tidy up something
            # that was doing no harm.
            blocks[i] = _NET_CFG_LINE_RE.sub("", blk)
            removed.append(res)
    return ("".join(blocks) if (added or removed) else text), added, removed


def migrate_libvirt_main_tf(text: str, variables_text: str = "") -> tuple[str, list[str]]:
    """Bring an EXISTING libvirt project's main.tf up to the current cloud-init re-run
    behaviour, in place (the infra row doesn't store the full spec, so we patch rather
    than re-render — which also preserves any hand-edits). Two idempotent patches:

      1. Fold a hash of the cloud-init into the NoCloud instance-id, so editing the
         account/password and re-applying changes the ISO → cloud-init re-runs.
      2. Add `lifecycle { replace_triggered_by = [the ci ISO] }` to the domain, so that
         changed ISO actually rebuilds the VM (a fresh boot) instead of updating the
         domain in place (which never re-runs cloud-init).

    Returns (new_text, notes). notes is empty when nothing changed (already current, or
    not a libvirt project). Only touches libvirt projects."""
    import re
    if 'libvirt_cloudinit_disk' not in text:
        return text, []
    notes = []
    # 1) instance-id hash — only if not already folded in.
    if 'filemd5(' not in text:
        new = re.sub(
            r'(instance-id: \$\{var\.name_prefix\}-\$\{count\.index \+ 1\})(\\n|")',
            r'\1-${substr(filemd5("${path.module}/cloudinit.cfg"), 0, 10)}\2',
            text, count=1)
        if new != text:
            text = new
            notes.append("instance-id now tracks the cloud-init (re-apply re-runs it)")
    # 2) domain replace_triggered_by — anchor on the unique cloudinit assignment so the
    #    lifecycle block lands INSIDE the libvirt_domain resource.
    if 'replace_triggered_by' not in text:
        anchor = 'cloudinit = libvirt_cloudinit_disk.ci[count.index].id'
        if anchor in text:
            text = text.replace(
                anchor,
                anchor + '\n\n  lifecycle {\n    replace_triggered_by = [libvirt_cloudinit_disk.ci[count.index].id]\n  }',
                1)
            notes.append("domain rebuilds on a cloud-init change (forces the reboot that applies it)")
    # 3) Size the VM disk. Older projects cloned the base image's tiny (~2GB) root with no
    #    size, so a VM fills up on the first apt update. Size the disk from var.disk_size
    #    (GB) so it's editable — the companion variables.tf gets the variable (default 20)
    #    via ensure_disk_size_var(). cloud-init growpart then expands the filesystem.
    if 'size' not in text and 'disk_size' not in text:   # no volume size set yet
        for anchor in ('base_volume_pool = var.pool', 'base_volume_id = libvirt_volume.base.id'):
            if anchor in text:
                text = text.replace(anchor, anchor + '\n  size             = var.disk_size * 1073741824', 1)
                notes.append("VM disk sized from var.disk_size (default 20GB — edit variables.tf to change)")
                break
    # 4) REMOVE an ACCIDENTAL `qemu_agent = true` an earlier SLEP release baked into
    #    every domain. With that flag the dmacvicar provider reads the VM address ONLY
    #    from the QEMU guest agent, not the DHCP lease — so at first boot, before the
    #    agent is up, every VM times out with "couldn't retrieve IP address of domain",
    #    regressing VMs that resolved fine via the lease. Strip only the BARE line
    #    (nothing after `true`); an INTENTIONAL bridge-network agent line carries a
    #    trailing `# sysible:net_mode=bridge` marker and is left alone, so a project the
    #    operator set to bridge mode keeps its agent. Idempotent (no-op when absent).
    if 'qemu_agent' in text:
        new = re.sub(r'\n[ \t]*qemu_agent[ \t]*=[ \t]*true[ \t]*(?=\n)', '', text)
        if new != text:
            text = new
            notes.append('removed a leftover qemu_agent from the VM(s) — it forced address '
                         'detection through the guest agent and timed out at first boot; back to '
                         'the DHCP lease (bridge-mode projects keep their agent)')
    # 5) Add an explicit DHCP network-config to the cloud-init ISO(s). RHEL-family
    #    images (Rocky/Alma/CentOS GenericCloud) don't bring the NIC up from cloud-
    #    init's IMPLICIT fallback the way Debian/Ubuntu do, so they never DHCP and the
    #    apply fails with "couldn't retrieve IP address of domain" while the Debian-
    #    family VMs on the same network succeed. Point every libvirt_cloudinit_disk at
    #    a network-config.cfg (the runner writes the file alongside main.tf). Anchor on
    #    each `user_data = file(.../cloudinit.cfg)` line; idempotent.
    #    PER IMAGE, in BOTH directions. Handing this file to every image is what
    #    took Arch and openSUSE off the network: cloud-init renders version-2
    #    network config only through Netplan / networkd / NetworkManager, those
    #    images have none of them, and a config that cannot be rendered also
    #    SUPPRESSES cloud-init's own DHCP fallback -- which was the thing bringing
    #    them up. So an existing project is repaired in both directions: the line
    #    is added where the image needs it and REMOVED where it does not, because
    #    the projects that are broken right now are the ones that already have it.
    if 'cloudinit.cfg")' in text:
        text, changed_add, changed_del = _apply_network_config_per_image(text, variables_text)
        if changed_add:
            notes.append('added an explicit DHCP network-config for the RHEL-family '
                         'VMs (' + ', '.join(changed_add) + ') so they bring their NIC '
                         'up and get a lease')
        if changed_del:
            notes.append('removed the explicit network-config from ' +
                         ', '.join(changed_del) + ' — cloud-init cannot render it on '
                         'those images and supplying it suppressed the built-in DHCP '
                         'they were relying on, so they booted with no address')
    # 6) Pass the host CPU through to the domain. RHEL-family guests (Rocky/Alma 9+)
    #    REQUIRE an x86-64-v2 CPU; on the default emulated QEMU CPU (v1) their glibc
    #    aborts ("CPU does not support x86-64-v2") and init panics at boot — the exact
    #    "stuck, no lease, no console" symptom — while Debian/Ubuntu still boot on v1.
    #    Add `cpu { mode = "host-passthrough" }` to every libvirt_domain that lacks a
    #    cpu mode. Anchor on each domain's cloudinit line; idempotent.
    #    PER DOMAIN, not per file. This guard used to be `'host-passthrough' not in
    #    text`, which reads the WHOLE main.tf: the moment one domain had the CPU,
    #    every other domain was skipped for good. In groups mode -- a resource per
    #    group, vm_arch, vm_suse, vm_ubuntu -- that strands exactly the guests that
    #    need it while the ones that boot fine on an emulated v1 CPU look healthy,
    #    which is indistinguishable from "only some distros fail" and sends the
    #    search to the network. Reproduced: three domains, one already patched, the
    #    other two left without a CPU and no note to say so.
    if 'cloudinit = libvirt_cloudinit_disk.' in text:
        blocks = re.split(r'(?=resource "libvirt_domain")', text)
        changed = False
        for i, blk in enumerate(blocks):
            if not blk.startswith('resource "libvirt_domain"'):
                continue
            if re.search(r'^\s*cpu\s*\{', blk, re.M):
                continue            # this domain already has one
            patched_blk = re.sub(
                r'(cloudinit = libvirt_cloudinit_disk\.\w+\[count\.index\]\.id)',
                r'cpu { mode = "host-passthrough" }\n  \1',
                blk, count=1)
            if patched_blk != blk:
                blocks[i] = patched_blk
                changed = True
        if changed:
            text = "".join(blocks)
            notes.append('set the VM CPU to host-passthrough so RHEL-family guests '
                         '(Rocky/Alma 9+) get the x86-64-v2 CPU they require and stop '
                         'panicking at boot')

    # 4b) GIVE THE FIRST BOOT LONGER THAN FIVE MINUTES.
    #
    #     `wait_for_lease = true` blocks the create until the VM takes a DHCP
    #     address, and the deadline for that is the resource's CREATE timeout,
    #     which dmacvicar/libvirt declares as five minutes. Five minutes covers
    #     define, start, boot, cloud-init AND DHCP between them.
    #
    #     Reported twice from one host: Arch VMs failing at "Still creating...
    #     [4m50s elapsed]" while ubuntu, suse and rocky succeeded, with both
    #     domains running, clean qemu logs, their cloud-init ISOs attached and
    #     -cpu host in the command line. Nothing had failed; eight VMs with one
    #     vCPU each were booting at once and the slowest image crossed five
    #     minutes. An existing project cannot pick up the new default by being
    #     re-rendered -- it is already written -- so it is migrated here.
    #
    #     PER DOMAIN, anchored on the same cloudinit line as the CPU above, for
    #     the same reason: in groups mode one resource per group means a
    #     whole-file guard patches the first and abandons the rest.
    if 'cloudinit = libvirt_cloudinit_disk.' in text:
        blocks = re.split(r'(?=resource "libvirt_domain")', text)
        changed = False
        for i, blk in enumerate(blocks):
            if not blk.startswith('resource "libvirt_domain"'):
                continue
            if re.search(r'^\s*timeouts\s*\{', blk, re.M):
                continue            # this domain already has one; leave it alone
            patched_blk = re.sub(
                r'(cloudinit = libvirt_cloudinit_disk\.\w+\[count\.index\]\.id)',
                r'\1\n  timeouts { create = "15m" }  '
                r'# the DHCP-lease wait; the provider default is 5m',
                blk, count=1)
            if patched_blk != blk:
                blocks[i] = patched_blk
                changed = True
        if changed:
            text = "".join(blocks)
            notes.append('gave each VM 15 minutes to boot and take an address '
                         'instead of the provider default of 5 -- several VMs '
                         'starting at once on a small host can exceed it, and the '
                         'apply then fails on a VM that was only slow')
    return text, notes


def ensure_disk_size_var(variables_text: str) -> tuple[str, bool]:
    """Ensure a libvirt project's variables.tf defines `disk_size` (GB), so the size
    added to main.tf by migrate_libvirt_main_tf resolves. Appends the variable with a
    20GB default if absent — the operator edits that default (or terraform.tfvars) to
    pick any size. Returns (text, changed)."""
    if 'disk_size' in variables_text:
        return variables_text, False
    block = ('\nvariable "disk_size" {\n  type    = number\n  default = 20   '
             '# VM root disk in GB — set to whatever you need (e.g. 100)\n}\n')
    sep = '' if variables_text.endswith('\n') else '\n'
    return variables_text + sep + block, True


def _render_proxmox(spec, keys):
    ssh_user = _opt(spec, "ssh_user", "ubuntu")
    key_hcl = ", ".join(_hcl(k.strip()) for k in keys if k and k.strip()) or ""
    main = f'''terraform {{
  required_providers {{
    proxmox = {{ source = "bpg/proxmox", version = "~> 0.60" }}
  }}
}}

provider "proxmox" {{}}  # endpoint/token via PROXMOX_VE_* env (attach a cloud credential)

resource "proxmox_virtual_environment_vm" "vm" {{
  count     = var.vm_count
  name      = "${{var.name_prefix}}-${{count.index + 1}}"
  node_name = var.node

  clone {{
    vm_id     = var.template_id
    node_name = var.node
  }}
  cpu {{
    cores = var.cores
  }}
  memory {{
    dedicated = var.memory
  }}
  disk {{
    datastore_id = var.datastore
    interface    = "scsi0"
    size         = var.disk_size
  }}
  network_device {{
    bridge = var.bridge
  }}
  initialization {{
    ip_config {{
      ipv4 {{
        address = "dhcp"
      }}
    }}
    user_account {{
      username = {_hcl(ssh_user)}
      keys     = [{key_hcl}]
    }}
  }}
}}
'''
    variables = _vars({
        "node": ("string", spec.get("node", "pve")),
        "template_id": ("number", int(spec.get("template_id", 9000))),
        "cores": ("number", int(spec.get("cores", 2))),
        "memory": ("number", int(spec.get("memory", 2048))),
        "disk_size": ("number", spec.get("disk_size", 20)),
        "datastore": ("string", spec.get("datastore", "local-lvm")),
        "bridge": ("string", spec.get("bridge", "vmbr0")),
        "vm_count": ("number", spec.get("count", 1)),
        "name_prefix": ("string", spec.get("name_prefix", "app")),
        "environment": ("string", spec.get("environment", "production")),
    })
    outputs = f'''output "sysible_hosts" {{
  value = [ for i, v in proxmox_virtual_environment_vm.vm : {{
    name = "${{var.name_prefix}}-${{i + 1}}"
    ip   = try(v.ipv4_addresses[1][0], "")
    user = {_hcl(ssh_user)}
  }} ]
}}
'''
    return {"main.tf": main, "variables.tf": variables, "outputs.tf": outputs}


def _render_gcp(spec, keys):
    ssh_user = _opt(spec, "ssh_user", "ubuntu")
    # GCE injects SSH keys via instance metadata `ssh-keys` (newline-separated
    # "user:key" lines) — no cloud-init file needed.
    ssh_keys = "\\n".join(f"{_hcl_inner(ssh_user)}:{_hcl_inner(k.strip())}" for k in keys if k and k.strip())
    main = f'''terraform {{
  required_providers {{
    google = {{ source = "hashicorp/google", version = "~> 5.0" }}
  }}
}}

provider "google" {{
  project = var.project
  region  = var.region
}}

resource "google_compute_instance" "vm" {{
  count        = var.vm_count
  name         = "${{var.name_prefix}}-${{count.index + 1}}"
  machine_type = var.machine_type
  zone         = var.zone

  boot_disk {{
    initialize_params {{
      image = var.image
      size  = var.disk_size
    }}
  }}
  network_interface {{
    network = "default"
    access_config {{}}   # ephemeral public IP
  }}
  metadata = {{
    ssh-keys = "{ssh_keys}"
  }}
  labels = {{
    environment = var.environment
    managed_by  = "slep"
  }}
}}
'''
    variables = _vars({
        "project": ("string", spec.get("project", "my-project")),
        "region": ("string", spec.get("region", "us-central1")),
        "zone": ("string", spec.get("zone", "us-central1-a")),
        "machine_type": ("string", spec.get("machine_type", "e2-small")),
        "image": ("string", spec.get("image", "ubuntu-os-cloud/ubuntu-2204-lts")),
        "disk_size": ("number", spec.get("disk_size", 20)),
        "vm_count": ("number", spec.get("count", 1)),
        "name_prefix": ("string", spec.get("name_prefix", "app")),
        "environment": ("string", spec.get("environment", "production")),
    })
    outputs = f'''output "sysible_hosts" {{
  value = [ for i, v in google_compute_instance.vm : {{
    name = "${{var.name_prefix}}-${{i + 1}}"
    ip   = try(v.network_interface[0].access_config[0].nat_ip, "")
    user = {_hcl(ssh_user)}
  }} ]
}}
'''
    return {"main.tf": main, "variables.tf": variables, "outputs.tf": outputs}


def _render_azure(spec, keys):
    ssh_user = _opt(spec, "ssh_user", "azureuser")
    # admin_ssh_key takes the deploy key; the Controller key (if any) goes in via
    # cloud-init custom_data so it also lands in authorized_keys.
    ctrl_keys = [k for k in keys[1:] if k and k.strip()]
    main = f'''terraform {{
  required_providers {{
    azurerm = {{ source = "hashicorp/azurerm", version = "~> 3.0" }}
  }}
}}

provider "azurerm" {{
  features {{}}
}}

resource "azurerm_resource_group" "rg" {{
  name     = "${{var.name_prefix}}-rg"
  location = var.location
}}

resource "azurerm_virtual_network" "vnet" {{
  name                = "${{var.name_prefix}}-vnet"
  address_space       = ["10.0.0.0/16"]
  location            = azurerm_resource_group.rg.location
  resource_group_name = azurerm_resource_group.rg.name
}}

resource "azurerm_subnet" "subnet" {{
  name                 = "${{var.name_prefix}}-subnet"
  resource_group_name  = azurerm_resource_group.rg.name
  virtual_network_name = azurerm_virtual_network.vnet.name
  address_prefixes     = ["10.0.1.0/24"]
}}

resource "azurerm_public_ip" "pip" {{
  count               = var.vm_count
  name                = "${{var.name_prefix}}-${{count.index + 1}}-pip"
  location            = azurerm_resource_group.rg.location
  resource_group_name = azurerm_resource_group.rg.name
  allocation_method   = "Static"
}}

resource "azurerm_network_interface" "nic" {{
  count               = var.vm_count
  name                = "${{var.name_prefix}}-${{count.index + 1}}-nic"
  location            = azurerm_resource_group.rg.location
  resource_group_name = azurerm_resource_group.rg.name
  ip_configuration {{
    name                          = "internal"
    subnet_id                     = azurerm_subnet.subnet.id
    private_ip_address_allocation = "Dynamic"
    public_ip_address_id          = azurerm_public_ip.pip[count.index].id
  }}
}}

resource "azurerm_linux_virtual_machine" "vm" {{
  count                 = var.vm_count
  name                  = "${{var.name_prefix}}-${{count.index + 1}}"
  resource_group_name   = azurerm_resource_group.rg.name
  location              = azurerm_resource_group.rg.location
  size                  = var.vm_size
  admin_username        = var.admin_user
  network_interface_ids = [azurerm_network_interface.nic[count.index].id]
  # custom_data is force-new on azurerm_linux_virtual_machine, so editing the
  # account/password and re-applying recreates the VM — cloud-init runs fresh.
  custom_data           = base64encode(file("${{path.module}}/cloudinit.cfg"))

  admin_ssh_key {{
    username   = var.admin_user
    public_key = var.ssh_public_key
  }}
  os_disk {{
    caching              = "ReadWrite"
    storage_account_type = "Standard_LRS"
  }}
  source_image_reference {{
    publisher = "Canonical"
    offer     = "0001-com-ubuntu-server-jammy"
    sku       = "22_04-lts"
    version   = "latest"
  }}
}}
'''
    variables = _vars({
        "location": ("string", spec.get("location", "eastus")),
        "vm_size": ("string", spec.get("vm_size", "Standard_B1s")),
        "admin_user": ("string", ssh_user),
        "ssh_public_key": ("string", spec.get("ssh_public_key", "")),
        "vm_count": ("number", spec.get("count", 1)),
        "name_prefix": ("string", spec.get("name_prefix", "app")),
        "environment": ("string", spec.get("environment", "production")),
    })
    outputs = f'''output "sysible_hosts" {{
  value = [ for i, v in azurerm_linux_virtual_machine.vm : {{
    name = "${{var.name_prefix}}-${{i + 1}}"
    ip   = try(v.public_ip_address, azurerm_public_ip.pip[i].ip_address, "")
    user = {_hcl(ssh_user)}
  }} ]
}}
'''
    return {"main.tf": main, "variables.tf": variables, "outputs.tf": outputs,
            "cloudinit.cfg": _cloudinit(ssh_user, ctrl_keys, _opt(spec, "ssh_password", ""))}


_RENDERERS = {"aws": _render_aws, "digitalocean": _render_digitalocean,
              "libvirt": _render_libvirt, "proxmox": _render_proxmox,
              "gcp": _render_gcp, "azure": _render_azure}


def _vars(defs: dict) -> str:
    out = []
    for name, (typ, default) in defs.items():
        if typ == "string":
            dv = _hcl(default)          # escaped — user values can't break out of the literal
        else:
            dv = str(default)
        out.append(f'variable "{name}" {{\n  type    = {typ}\n  default = {dv}\n}}\n')
    return "\n".join(out)


def _outputs(resource: str, ip_attr: str, ssh_user: str) -> str:
    return (f'output "sysible_hosts" {{\n'
            f'  value = [ for i, r in {resource} : {{\n'
            f'    name = "${{var.name_prefix}}-${{i + 1}}"\n'
            f'    ip   = r.{ip_attr}\n'
            f'    user = {_hcl(ssh_user)}\n'
            f'  }} ]\n}}\n')


# --- Which generator wrote a project's Terraform ----------------------------
# A project's .tf is written ONCE, at creation, and then lives in the project
# directory. Updating SLEP does not touch it. So a fix to this module reaches new
# projects only, and an existing project keeps whatever it was born with --
# silently, with nothing on screen saying so.
#
# That cost an evening. A project generated before the host-passthrough CPU was
# added has VMs that abort in glibc at boot on Rocky/Alma 9+, Arch and openSUSE;
# Debian and Ubuntu boot fine on the same emulated CPU. The visible symptom is not
# a boot error -- it is the provider timing out with "couldn't retrieve IP address
# of domain", which sends the operator to investigate DHCP, bridges and the guest
# agent, none of which are wrong.
#
# So stamp the generator into the file, and keep a note of what each bump changed
# in the operator's terms: "your Terraform is old" is useless without "and here is
# what it is missing".
TF_GENERATOR_VERSION = 2

TF_GENERATOR_CHANGES = {
    2: ("VMs are given the host CPU (cpu mode = host-passthrough). Without it, "
        "Rocky/Alma 9+, Arch and openSUSE abort in glibc at boot and never reach "
        "the network, so the apply fails with \"couldn't retrieve IP address of "
        "domain\" rather than anything that looks like a boot problem. Debian and "
        "Ubuntu are unaffected, which is why only some VMs fail."),
}

# `$`, not `\Z`, and deliberately: re.M makes this a LINE scanner over a
# whole Terraform file, so the anchor has to be end-of-LINE. (A blanket
# sweep of `$` -> `\Z` across the platform's input validators caught this
# one by mistake and the suite said so immediately: with `\Z` the stamp is
# only ever found when it is the last thing in the file, which it never is.)
_TF_STAMP_RE = re.compile(r"^#\s*sysible:tf-generator=(\d+)\s*$", re.M)


def _tf_header() -> str:
    """Prepended to the generated main.tf so the file says who wrote it."""
    return (
        "# Generated by Sysible SLEP. Do not hand-edit if you intend to regenerate:\n"
        "# Edit VMs -> Regenerate Terraform rewrites this file. Destroy the VMs first,\n"
        "# because regenerating changes what Terraform will build.\n"
        f"# sysible:tf-generator={TF_GENERATOR_VERSION}\n\n")


def tf_generator_version(text: str) -> int:
    """Which generator wrote this main.tf. Unstamped means it predates the stamp."""
    m = _TF_STAMP_RE.search(text or "")
    return int(m.group(1)) if m else 1


def tf_missing_changes(version: int) -> list:
    """What a project at `version` would gain by being regenerated, newest last."""
    return [TF_GENERATOR_CHANGES[v] for v in sorted(TF_GENERATOR_CHANGES) if v > version]


def generate(provider: str, spec: dict, controller_key: str = "", deploy_key: str = "",
             managed_key: str = "") -> dict:
    """Return {filename: content} for the chosen provider + options. Keys baked into
    cloud-init (so the machine is reachable after boot), each a separate
    authorized_keys entry:
      * `managed_key` — SLEP's OWN managed public key, so its default "SLEP managed
        key" credential can always log in to a VM it built (no manual key
        distribution needed);
      * `deploy_key` — the public half of a chosen SLEP SSH credential (when the
        operator picks one for the cadence's Ansible steps);
      * `controller_key` — so a connected Controller can reach it;
      * the operator's typed `ssh_public_key`.
    Blank/duplicate keys are dropped by the cloud-init renderer."""
    if provider not in _RENDERERS:
        raise ValueError(f"unknown provider '{provider}'")
    keys = [managed_key, deploy_key, controller_key, spec.get("ssh_public_key", "")]
    files = _RENDERERS[provider](spec, keys)
    # Stamp in ONE place rather than in every renderer -- a provider added later
    # would otherwise ship unstamped and read as "generated before the stamp".
    if files.get("main.tf"):
        files["main.tf"] = _tf_header() + files["main.tf"]
    # Shipped with every project so the pipeline's first step can make the
    # hosts able to run modules at all. See _BOOTSTRAP_YML.
    files["bootstrap-python.yml"] = _BOOTSTRAP_YML
    return files


# --- Lifecycle cadence scaffolds -------------------------------------------
# After Create (Terraform/OpenTofu), the recommended flow is Configure (Ansible)
# (Maintain was a third stage, driven by Salt; that is Sysible Baseline's job
# now). These write a sensible starter file into the same project
# so the operator can go straight from built VMs to configuring and maintaining
# them, without hand-typing the scaffolding.
# Everything a scaffolded playbook needs before its own first play: the
# bootstrap, so the playbook works on an image whose /usr/bin/python3 is too old
# for Ansible's modules -- openSUSE Leap's is 3.6 -- without the operator having
# to know that, find a second file, and add it as a pipeline step.
#
# Two plays in one file, because gather_facts is per-play: play 1 prepares the
# interpreter with gathering OFF (gathering is the thing that fails), play 2
# configures the host with it on.
_CONFIGURE_HEAD = """---
# Make every host able to run Ansible's own modules, BEFORE the play below.
#
# bootstrap-python.yml ships with this project. It is a play of its own with
# gather_facts off, because on an image whose /usr/bin/python3 is too old for
# Ansible's modules -- openSUSE Leap's is 3.6 -- the implicit fact gathering is
# itself what fails, before any task could fix it. gather_facts is per-play, so
# this has to be a separate play, which is why it is imported rather than being
# a task below.
#
# Delete this line if every image you target already ships Python >= 3.9.
- ansible.builtin.import_playbook: bootstrap-python.yml

"""

_CONFIGURE_YML = """\
# Configure — Ansible. Runs after the VMs exist (Create step). Target the hosts
# you enrolled (pick the inventory built from your Controller environment), and
# install / set up software here. Run it from the IDE: press Run -> Ansible.
- name: Configure {name}
  hosts: all
  become: true
  gather_facts: true
  pre_tasks:
    # Freshly-built cloud VMs ship with an EMPTY/stale apt cache, so a package
    # install fails with "No package matching '<pkg>' is available" until the cache
    # is refreshed — even though the package installs fine by hand after a later
    # `apt update`. Refresh it once up front (Debian/Ubuntu only; other families
    # skip this). cache_valid_time avoids re-fetching on every run.
    - name: Refresh the apt cache (Debian/Ubuntu)
      ansible.builtin.apt:
        update_cache: true
        cache_valid_time: 3600
      when: ansible_facts['os_family'] == 'Debian'
  tasks:
    - name: Ping the hosts
      ansible.builtin.ping:

    - name: Install base packages
      ansible.builtin.package:
        name:
          - htop
          - curl
        state: present
"""

_SCAFFOLDS = {
    # IMPORTED, not copied in. import_playbook pulls in the file that already
    # ships with every infrastructure project, so there is ONE copy of the
    # bootstrap on disk: fixing it fixes every playbook that imports it, and an
    # operator reading the playbook can see what runs before their own work.
    # Only the configure half is run through .format() -- the imported file
    # contains Jinja, and str.format would eat its braces.
    "configure": ("configure.yml",
                  lambda name: (_CONFIGURE_HEAD
                                + _CONFIGURE_YML.format(name=name or "hosts"))),
    # "maintain" was a Salt .sls scaffold. Keeping hosts in a declared state
    # over time is Sysible Baseline's job now; SLEP scaffolds the things that
    # BUILD a host, not the states that hold it there.
}


# A playbook that makes a host able to run Ansible's own modules, shipped with
# every infrastructure project so it can be the pipeline's first step.
#
# WHY THIS EXISTS AS A PLAYBOOK AND NOT A BUILDING BLOCK. Ansible ships Python
# modules to the target and ansible-core 2.21 needs Python >= 3.9 there.
# openSUSE Leap ships /usr/bin/python3 = 3.6, so the IMPLICIT FACT GATHERING
# fails before the first task of the operator's playbook runs. A task snippet
# can never fix that -- by the time a task could run, gathering has already
# failed. It has to be its own play, with gather_facts off.
#
# `raw` runs a shell command over SSH and ships no module at all (its action
# plugin calls _low_level_execute_command), so it works on a host where nothing
# else does.
#
# AND IT MAKES THE FAILURE VISIBLE. The same work is attempted at first boot by
# cloud-init, where a failure is silent, lands on no screen, and is discovered
# one playbook run later. Here it is a pipeline step: the package manager's own
# error goes into the run log, the step goes red, and the run stops.
#
# It sets no fact: facts do not survive into the NEXT pipeline step, which is a
# separate ansible-playbook invocation. It makes the PATH exist instead, which
# is what each VM's inventory row already points at.
# The bootstrap PLAY. Kept apart from the file around it so the same play can
# be the first play of a scaffolded playbook, which is the better shape:
# gather_facts is per-PLAY, so play 1 can prepare the interpreter with
# gather_facts off and play 2 configure the host with it on -- one file, one
# step, nothing for an operator to remember to wire up.
_BOOTSTRAP_PLAY = """- name: Give every host a Python that Ansible can use
  hosts: all
  gather_facts: false
  become: true
  tasks:
    - name: Find a usable Python, installing one if this image has none
      # raw ships no module, so it runs where nothing else can.
      ansible.builtin.raw: |
        # WAIT FOR CLOUD-INIT, AND WAIT PROPERLY. On SUSE it is installing the
        # very interpreter this task is looking for, and it HOLDS THE PACKAGE
        # MANAGER LOCK the whole time it does. Five minutes was a number with
        # nothing behind it: cloud-init was still going, this gave up, said
        # "carrying on", and walked straight into
        #   System management is locked by the application with pid 1465 (zypper).
        # Giving up early does not get the work done sooner, it guarantees a
        # collision with the process doing the work.
        if command -v cloud-init >/dev/null 2>&1; then
          i=0
          while [ $i -lt 240 ]; do
            cloud-init status 2>/dev/null | grep -qE 'status: (done|error|disabled)' && break
            [ $i -eq 0 ] && echo "waiting for cloud-init to finish first boot"
            [ $i -gt 0 ] && [ $((i % 60)) -eq 0 ] \
              && echo "still waiting for cloud-init ($((i / 12)) minutes)"
            sleep 5
            i=$((i + 1))
          done
          [ $i -ge 240 ] && echo "cloud-init still running after 20 minutes; continuing anyway"
        fi
        pick() {
          for p in /usr/bin/python3.14 /usr/bin/python3.13 /usr/bin/python3.12 \\
                   /usr/bin/python3.11 /usr/bin/python3.10 /usr/bin/python3.9 \\
                   /usr/bin/python3; do
            [ -x "$p" ] || continue
            "$p" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)' \\
              >/dev/null 2>&1 || continue
            echo "$p"; return 0
          done
          return 1
        }
        p="$(pick)" || p=""
        if [ -z "$p" ]; then
          echo "no usable python on this host; installing one"
          # Output is kept: the package manager error is the thing that
          # was missing every time this failed at first boot.
          install_python() {
            if command -v zypper >/dev/null 2>&1; then
              zypper --non-interactive --gpg-auto-import-keys refresh 2>&1 || true
              for n in python313 python312 python311; do
                zypper --non-interactive install "$n" 2>&1 \
                  && { echo "INSTALLED $n"; return 0; }
              done
              return 1
            elif command -v apt-get >/dev/null 2>&1; then
              apt-get update 2>&1 || true
              apt-get install -y python3 2>&1 && { echo "INSTALLED python3"; return 0; }
              return 1
            elif command -v dnf >/dev/null 2>&1; then
              dnf install -y python3 2>&1 && { echo "INSTALLED python3"; return 0; }
              return 1
            elif command -v yum >/dev/null 2>&1; then
              yum install -y python3 2>&1 && { echo "INSTALLED python3"; return 0; }
              return 1
            fi
            echo "no supported package manager on this host"
            return 1
          }
          # A HELD LOCK IS NOT A MISSING PACKAGE. Every package manager refuses
          # while another holds it, and the right answer is to wait, not to
          # report the package unavailable. Three installs fired back to back
          # produced four lock messages and a verdict of "no Python is
          # available" on a host where Python was being installed at that
          # moment. Up to ten minutes, which is a wait, not a hang.
          busy=0
          t=0
          # Overridable so a test can exercise the retry in a second rather than
          # in ten minutes. Same reason sysiblectl takes SYSIBLE_CERT_VERIFY_TRIES:
          # the right wait for an operator is the wrong one for a test suite, and
          # a retry nothing ever runs is a retry nobody has checked.
          _pmsleep="${SLEP_PM_RETRY_SLEEP:-20}"
          while [ $t -lt 30 ]; do
            out="$(install_python 2>&1)"
            rc=$?
            printf '%s\\n' "$out"
            [ $rc -eq 0 ] && break
            case "$out" in
              *"is locked"*|*"Could not get lock"*|*"currently holding"*|*"Unable to acquire"*)
                busy=1
                [ $t -eq 0 ] && echo "the package manager is busy; waiting for it to finish"
                sleep "$_pmsleep"
                t=$((t + 1))
                continue ;;
            esac
            break
          done
          p="$(pick)" || p=""
        fi
        if [ -z "$p" ]; then
          # SAY WHAT ACTUALLY STOPPED IT. "No Python is available" sent a day of
          # debugging at the image and the repositories, when the host was
          # simply busy installing it.
          if [ "$busy" = 1 ]; then
            echo "FAILED: the package manager stayed locked by another process"
            echo "        (usually cloud-init still running its own installs),"
            echo "        so no Python could be installed here"
          else
            echo "FAILED: no Python >= 3.9 is available on this host"
          fi
          exit 1
        fi
        mkdir -p /usr/local/bin
        ln -sf "$p" /usr/local/bin/python3-sysible
        # Verify the link. Without this the task reported success on a host
        # where it had not been created.
        if [ ! -e /usr/local/bin/python3-sysible ]; then
          echo "FAILED: could not create /usr/local/bin/python3-sysible"
          exit 1
        fi
        echo "python3-sysible -> $p"
      register: slep_bootstrap
      changed_when: "'INSTALLED' in slep_bootstrap.stdout"

    - name: Say what each host ended up with
      ansible.builtin.debug:
        msg: "{{ slep_bootstrap.stdout_lines | default([]) | last }}"
"""

_BOOTSTRAP_YML = """---
# Run this as the FIRST step of a pipeline, before any playbook that uses
# modules. Safe and quick to re-run: on a host that already has a usable
# interpreter it only re-points the symlink.
#
# Ansible needs Python >= 3.9 ON THE TARGET to run its modules. openSUSE Leap
# ships /usr/bin/python3 = 3.6, so without this every task -- including fact
# gathering -- fails with:
#
#     SyntaxError: future feature annotations is not defined
#
# gather_facts: false is REQUIRED here. Gathering is the thing that fails.
""" + _BOOTSTRAP_PLAY


def bootstrap_playbook() -> str:
    """The bootstrap, as a standalone playbook the RUNNER can prepend.

    Same text that ships in every infrastructure project, so there is still one
    source: a project's copy, a scaffolded import and the one SLEP runs itself
    cannot say different things.
    """
    return _BOOTSTRAP_YML


def scaffold(stage: str, project_name: str = "") -> tuple:
    """(filename, content) for a cadence stage: 'configure' (Ansible)."""
    entry = _SCAFFOLDS.get((stage or "").strip().lower())
    if not entry:
        raise ValueError(f"unknown stage '{stage}'")
    fname, render = entry
    return fname, render(project_name)


# The path the cloud-init above links on every VM SLEP builds, and the DEFAULT
# for those VMs' inventory rows.
#
# Asked for as "I can only put the environment variables into the inventory
# after the VMs have been created so I can't put it in during the build phase.
# Can we default to python3-sysible so we don't hit a problem?" -- which is
# right: the field was optional, the operator had to know openSUSE needed it,
# and the one image that needs it is the one where getting it wrong fails every
# task of every run.
#
# Safe to default ONLY because the link is now made solely when the interpreter
# it points at can actually run a module. While it fell back to /usr/bin/python3
# this default would have GUARANTEED the 3.6 failure on Leap instead of risking
# it.
# Linking is done TWICE, and the first time is the point.
#
# It used to run once, at the END of the setup script -- after the
# cross-distro installs of sshd and qemu-guest-agent. On Ubuntu that means
# after `apt-get update && apt-get install`, which at first boot contends
# with unattended-upgrades for the dpkg lock and can take minutes. Terraform
# reports the VM as soon as SSH answers, so Ansible could reach the host
# while the script was still inside apt and the link did not exist yet.
#
# That was harmless only while nothing depended on the link: Ubuntu used
# Ansible's own discovery. Making the link the DEFAULT interpreter for built
# VMs turned a latent ordering bug into a failed run --
#     /bin/sh: 1: /usr/local/bin/python3-sysible: not found
# on ubuntu-lab-1 and -2, while arch and rocky (no apt, script finished in
# time) were fine.
#
# So: link FIRST, from whatever the image already ships, before anything
# slow runs. Then link again after the SUSE python install, which is the
# only case where a better interpreter appears later. The second pass is a
# no-op everywhere else.
_PY_LINK = (
    "mkdir -p /usr/local/bin; rm -f /usr/local/bin/python3-sysible; for _p in /usr/bin/python3.14 /usr/bin/python3.13 /usr/bin/python3.12 /usr/bin/python3.11 /usr/bin/python3.10 /usr/bin/python3.9 /usr/bin/python3; do [ -x \"$_p\" ] || continue; \"$_p\" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)' >/dev/null 2>&1 || continue; ln -sf \"$_p\" /usr/local/bin/python3-sysible; echo \"sysible: python3-sysible -> $_p\" >> /var/log/sysible-python.log; break; done || true"
)

_PY_LINK_CHECK = (
    "[ -e /usr/local/bin/python3-sysible ] || echo 'sysible: NO python >= 3.9 on this image; Ansible cannot run its modules here' >> /var/log/sysible-python.log"
)


SYSIBLE_PYTHON = "/usr/local/bin/python3-sysible"

# The opt-out, for an operator who wants Ansible's own discovery instead. Stored
# like any other value and recognised at import; it never reaches an inventory.
INTERPRETER_DISCOVER = "discover"


def python_interpreters(spec) -> dict:
    """{VM-name prefix: ansible_python_interpreter} for this spec.

    The Terraform output carries only name, ip and user, so a built VM is matched
    back to the group that made it by its NAME -- which is exactly what the
    renderer builds it from (`_hostslug(group name)` + "-" + index). One function,
    so the inventory builder cannot drift from the generator on how that name is
    spelled.

    Groups mode gives a prefix per group; the single-image path gives one for its
    own prefix. Empty values are left out, so a spec that sets nothing produces
    nothing and Ansible's own discovery stands.
    """
    out = {}
    groups = spec.get("groups")
    if isinstance(groups, list) and groups:
        for i, g in enumerate(groups):
            interp = _one_line(str((g or {}).get("python_interpreter") or "")).strip()
            if interp:
                out[_hostslug((g or {}).get("name"), f"vm{i + 1}")] = interp
        return out
    interp = _one_line(str(_opt(spec, "python_interpreter", "") or "")).strip()
    if interp:
        out[_one_line(str(_opt(spec, "name_prefix", "") or "")).strip() or "app"] = interp
    return out
