"""The saved pipeline threw away its base images every run, then re-fetched them.

    "Go over slep again and figure out why this pipeline isn't working. There is
     no reason that this shouldn't work and shouldn't be scaleable to 100 VMs"

Step 1 of sysible-virt is `terraform destroy`, which destroyed libvirt_volume.
base_* along with everything else. Step 2 then re-downloaded ~4 GB from four
mirrors. Every run. That download is what has been failing:

  * the libvirt provider holds ONE mutex per storage pool for the whole of a
    create (resource_libvirt_volume.go, cloudinit_def.go, v0.7.6), so the four
    images download strictly one after another no matter what terraform does;
  * libvirt_volume declares no Timeouts block, so each gets the SDK's fixed
    20 minutes, counted from when terraform STARTS it, not when it wins the lock.

Run #175: 4m15s, 13m5s, 18m0s, then "context deadline exceeded" on the fourth,
and every 4 KB cloud-init ISO reporting "Creation complete after 20m27s" because
that is how long it queued. The base images are the one part of a build that
costs gigabytes and never changes between runs.

So a destroy now targets everything EXCEPT the base images -- by resource
address, so it is three flags per group whether the group builds 2 VMs or 200 --
and the apply only drops to one-at-a-time while an image still has to be fetched.

Two things this must NOT do, each with a test: keep a base image whose download
died partway (every future VM would clone a truncated disk), and go on running
one-at-a-time once the images are in, which at 100 VMs is an hour of domains in
series instead of six minutes.

Run: pytest tests/test_a_build_does_not_redownload_what_it_already_has.py
"""
import json

import pytest

import backend.db as db
import backend.infra as infra
import backend.runners.terraform_runner as tr


GROUPS = [
    {"name": "rocky lab", "count": 2, "base_image":
     "https://download.rockylinux.org/pub/rocky/9/images/x86_64/Rocky-9-GenericCloud-Base.latest.x86_64.qcow2"},
    {"name": "suse lab", "count": 2, "base_image":
     "https://download.opensuse.org/distribution/leap/15.6/appliances/openSUSE-Leap-15.6-Minimal-VM.x86_64-Cloud.qcow2"},
]


@pytest.fixture
def proj(tmp_path, monkeypatch):
    """A project whose main.tf is the REAL generator's output, not a hand-written
    imitation of it -- the old sweep's bug was a regex that matched nothing a
    real multi-group project produces."""
    spec = {"uri": "qemu:///system", "pool": "default", "network": "homelab",
            "ssh_user": "admin", "groups": GROUPS}
    files = infra._render_libvirt_groups(spec, ["ssh-ed25519 AAAA test"], GROUPS)
    (tmp_path / "main.tf").write_text(files["main.tf"])
    monkeypatch.setattr(db, "project_dir", lambda p: tmp_path)
    return tmp_path


def _state(d, *resources):
    """terraform.tfstate holding these (type, name, count) resources."""
    d.joinpath("terraform.tfstate").write_text(json.dumps({"version": 4, "resources": [
        {"type": t, "name": n, "instances": [{"index_key": i} for i in range(c)]}
        for t, n, c in resources]}))


BUILT = (("libvirt_volume", "base_rocky_lab", 1), ("libvirt_volume", "base_suse_lab", 1),
         ("libvirt_volume", "disk_rocky_lab", 2), ("libvirt_volume", "disk_suse_lab", 2),
         ("libvirt_cloudinit_disk", "ci_rocky_lab", 2), ("libvirt_cloudinit_disk", "ci_suse_lab", 2),
         ("libvirt_domain", "vm_rocky_lab", 2), ("libvirt_domain", "vm_suse_lab", 2))


# ------------------------------------------------- destroy keeps the images

def test_destroy_leaves_the_base_images_alone(proj):
    _state(proj, *BUILT)
    tgts = tr._destroy_targets(1)
    assert not [t for t in tgts if ".base_" in t], tgts


def test_destroy_still_removes_every_vm_disk_and_iso(proj):
    _state(proj, *BUILT)
    assert sorted(tr._destroy_targets(1)) == [
        "libvirt_cloudinit_disk.ci_rocky_lab", "libvirt_cloudinit_disk.ci_suse_lab",
        "libvirt_domain.vm_rocky_lab", "libvirt_domain.vm_suse_lab",
        "libvirt_volume.disk_rocky_lab", "libvirt_volume.disk_suse_lab"]


def test_the_target_list_does_not_grow_with_the_fleet(proj):
    """THE SCALING CLAIM. `-target=X` covers every instance of X, so a hundred VMs
    a group is the same six flags as two. A per-instance list would be 300."""
    _state(proj, *[(t, n, 100 if c > 1 else 1) for t, n, c in BUILT])
    assert len(tr._destroy_targets(1)) == 6


def test_a_project_with_no_base_images_destroys_as_before(proj):
    """Nothing to protect -> no targeting, so the old whole-config destroy stands."""
    _state(proj, ("libvirt_domain", "vm_rocky_lab", 2))
    assert tr._destroy_targets(1) is None


def test_an_unreadable_state_destroys_as_before(proj):
    proj.joinpath("terraform.tfstate").write_text("{ not json")
    assert tr._destroy_targets(1) is None


def test_a_state_of_nothing_but_images_targets_nothing(proj):
    """Destroying "everything except the images" is nothing at all here. It must
    come back empty, NOT None -- None means a plain destroy, which would take the
    images the operator just chose to keep."""
    _state(proj, ("libvirt_volume", "base_rocky_lab", 1))
    assert tr._destroy_targets(1) == []


# ---------------------------------------- a broken image is never kept

def test_a_built_base_image_is_kept(proj):
    _state(proj, *BUILT)
    assert sorted(tr._kept_base_volumes(1)) == ["rocky-lab-base.qcow2", "suse-lab-base.qcow2"]


def test_an_image_whose_download_died_is_not_kept(proj):
    """Run #175's rocky image hit the 20-minute deadline. A failed create is not
    in state, but the half-written volume can still be in the pool -- and every
    VM cloning it would inherit the damage."""
    _state(proj, *[r for r in BUILT if r[1] != "base_rocky_lab"])
    assert tr._kept_base_volumes(1) == {"suse-lab-base.qcow2"}


def test_an_unreadable_state_keeps_everything_rather_than_sweeping_it(proj):
    """A sweep that cannot tell removes nothing. Deleting a good 1 GB image
    because a file would not parse is not a trade worth making."""
    proj.joinpath("terraform.tfstate").write_text("{ not json")
    assert sorted(tr._kept_base_volumes(1)) == ["rocky-lab-base.qcow2", "suse-lab-base.qcow2"]


def test_the_file_name_is_read_from_the_config_not_guessed(proj):
    """state names the RESOURCE (base_rocky_lab), the pool names the FILE
    (rocky-lab-base.qcow2). Two different slug functions produced those; a rule
    that turns underscores into hyphens is a guess that happens to work here."""
    assert tr._base_volume_files(1) == {"base_rocky_lab": "rocky-lab-base.qcow2",
                                        "base_suse_lab": "suse-lab-base.qcow2"}


# ------------------------------------- the sweep can see a multi-group project

def test_the_sweep_looks_for_names_the_project_actually_builds(proj):
    """It asked for the `name_prefix` variable and defaulted to "app". A
    multi-group config declares no such variable, so every regex in the sweep
    looked for "app-*" and matched nothing any multi-group project has ever
    created. It ran, found nothing, said nothing, and left the orphans."""
    assert "name_prefix" not in (proj / "main.tf").read_text()
    assert sorted(tr._project_name_slugs(1)) == ["rocky-lab", "suse-lab"]


# --------------------------------------- parallelism is a deadline, not a dial

def test_the_first_build_runs_one_at_a_time(proj):
    """Nothing in state: both images have to be downloaded, and anything started
    alongside them queues on its own 20-minute clock."""
    assert tr._apply_parallelism(1) == 1


def test_a_build_that_downloads_nothing_runs_at_full_speed(proj):
    """IT MUST NOT STAY AT ONE. Domains do not take the pool lock and each waits
    ~35s for a DHCP lease: a hundred of them is an hour in series and six minutes
    ten at a time. One-at-a-time is for the queue behind a download, nothing else."""
    _state(proj, *BUILT)
    assert tr._apply_parallelism(1) == tr._TF_DEFAULT_PARALLELISM > 1


def test_one_missing_image_is_enough_to_slow_the_apply_down(proj):
    _state(proj, *[r for r in BUILT if r[1] != "base_rocky_lab"])
    assert tr._pending_base_downloads(1) == ["base_rocky_lab"]
    assert tr._apply_parallelism(1) == 1


def test_it_says_which_image_it_is_waiting_on(proj):
    said = []
    tr._apply_parallelism(1, said.append)
    assert "rocky-lab" in "\n".join(said), said


# ------------------------------- the premises the whole fix rests on

def test_the_base_image_is_UPSTREAM_of_the_disks_that_clone_it(proj):
    """THE PREMISE. Keeping the base image through a destroy works because
    terraform does not destroy a target's DEPENDENCIES -- and the base volume is
    a dependency of each disk (`base_volume_id = libvirt_volume.base_X.id`), not
    a dependent of it.

    If the generator ever flips that -- say by giving the base volume a
    reference to something per-VM -- the direction reverses and targeting the
    disks would take the image with them. Pinned here because the config is the
    half of this that lives in SLEP."""
    import re
    main = (proj / "main.tf").read_text()
    for slug in ("rocky_lab", "suse_lab"):
        disk = re.search(r'resource "libvirt_volume" "disk_%s" \{(.*?)\n\}' % slug,
                         main, re.S)
        assert disk, slug
        assert f"base_volume_id = libvirt_volume.base_{slug}.id" in disk.group(1), disk.group(1)
        base = re.search(r'resource "libvirt_volume" "base_%s" \{(.*?)\n\}' % slug,
                         main, re.S)
        assert base, slug
        assert "disk_" not in base.group(1) and "vm_" not in base.group(1), (
            "the base image now references a per-VM resource, which reverses the "
            "dependency and makes a targeted destroy take it: " + base.group(1))


def test_every_resource_the_generator_emits_is_either_targeted_or_a_base_image(proj):
    """NOTHING MAY BE MISSED. The target list is built from state rather than
    from a list of types somebody remembered to update, so a resource type added
    to the generator later is covered without touching this code. Proved by
    deriving the set from the generated config itself."""
    import re
    main = (proj / "main.tf").read_text()
    declared = set(re.findall(r'resource "([a-z_]+)" "([A-Za-z0-9_]+)"', main))
    _state(proj, *[(t, n, 2) for t, n in declared])
    targeted = set(tr._destroy_targets(1))
    for t, n in declared:
        addr = f"{t}.{n}"
        if n.startswith("base_"):
            assert addr not in targeted, f"{addr} is a base image and must survive"
        else:
            assert addr in targeted, f"{addr} would survive a destroy and should not"


def test_a_resource_inside_a_module_is_not_dropped(proj):
    """The IDE lets the operator edit main.tf. A state reader that ignored a
    module's resources would hand _destroy_targets a list that quietly misses
    them -- they would survive a destroy that reported success."""
    proj.joinpath("terraform.tfstate").write_text(json.dumps({"version": 4, "resources": [
        {"type": "libvirt_volume", "name": "base_rocky_lab", "instances": [{}]},
        {"module": "module.extra", "type": "libvirt_domain", "name": "vm_extra",
         "instances": [{"index_key": 0}]},
    ]}))
    assert tr._destroy_targets(1) == ["module.extra.libvirt_domain.vm_extra"]


def test_a_data_source_is_never_a_destroy_target(proj):
    """Data sources are read, not created; targeting one is meaningless."""
    proj.joinpath("terraform.tfstate").write_text(json.dumps({"version": 4, "resources": [
        {"type": "libvirt_volume", "name": "base_rocky_lab", "instances": [{}]},
        {"mode": "data", "type": "libvirt_network", "name": "lookup", "instances": [{}]},
        {"mode": "managed", "type": "libvirt_domain", "name": "vm_rocky_lab",
         "instances": [{"index_key": 0}]},
    ]}))
    assert tr._destroy_targets(1) == ["libvirt_domain.vm_rocky_lab"]


# ------------------------------------ the claim is checked, not asserted

def _destroy_block():
    src = open(tr.__file__.replace(".pyc", ".py")).read()
    i = src.index('if action == "destroy":\n            # DID THE IMAGES')
    return src[i:src.index("_deep_destroy_libvirt(run", i)]


def test_the_destroy_records_what_it_meant_to_keep_before_it_runs():
    """A check after the fact needs a before. Reading the state only afterwards
    could not tell "kept" from "never had one"."""
    src = open(tr.__file__.replace(".pyc", ".py")).read()
    i = src.index("_base_before = (_kept_base_volumes(")
    j = src.index("rc = run_action(upgrade=False)", i)
    assert j > i, "the snapshot must be taken BEFORE the destroy runs"
    assert 'if action == "destroy"' in src[i:j]


def test_a_destroy_that_loses_the_images_says_so():
    """THE POINT OF THE CHECK. Keeping them through a targeted destroy rests on
    terraform sparing a target's dependencies -- true as far as I can establish,
    and NOT something this repository can execute to prove. So the run checks
    its own claim: if the images are gone the next apply just re-downloads, as
    before, and the operator hears it here instead of from a 20-minute wait."""
    blk = _destroy_block()
    assert "_base_before - still" in blk, blk
    assert "download them again" in blk, blk


def test_a_destroy_that_keeps_them_says_that_too():
    """Silence on success would leave the operator guessing which way it went."""
    blk = _destroy_block()
    assert "survived the destroy as" in blk, blk


def test_a_targeted_destroy_that_fails_falls_back_to_a_plain_one():
    """THE FLOOR. Keeping the images is an optimisation; the teardown is the job.
    If targeting is what broke the destroy, the step must still tear down -- by
    running the destroy it always used to run, giving up the saving. Without
    this, a change made to save a download could cost somebody their teardown,
    which is a strictly worse trade than the one it was meant to improve."""
    src = open(tr.__file__.replace(".pyc", ".py")).read()
    i = src.index("A TARGETED DESTROY MUST NEVER BE WORSE")
    j = src.index("Self-heal tier 1", i)
    blk = src[i:j]
    assert 'action == "destroy" and rc != 0' in blk, blk
    assert "_destroy_untargeted[0] = True" in blk, blk
    assert "rc = run_action(" in blk, blk


def test_the_fallback_builds_a_plain_command_not_the_same_one_again():
    """A retry that re-targets is not a fallback, it is the same failure twice."""
    src = open(tr.__file__.replace(".pyc", ".py")).read()
    assert "tgts = None if _destroy_untargeted[0] else _destroy_targets(" in src


def test_the_flag_exists_before_the_first_run():
    """run_action closes over it, so it has to be bound before the first call or
    the destroy dies with NameError instead of running."""
    src = open(tr.__file__.replace(".pyc", ".py")).read()
    assert src.index("_destroy_untargeted = [False]") < src.index(
        "        rc = run_action(upgrade=False)")
