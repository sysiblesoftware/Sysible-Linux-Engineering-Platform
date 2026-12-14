"""Base images come from the local cache when one is configured.

Asked for as "a containerized repo to house cloud images and container images
kind of like artifactory does so I don't have to download these all the time".
The cache existing is not the same as anything using it, so this is the half
that makes it do the thing it was built for.

TWO WAYS THIS GOES WRONG SILENTLY, and both are asserted here rather than left
to a comment:

  * a host offered in the image picker with no entry in the rewrite table keeps
    downloading from upstream while looking covered -- nothing fails, the cache
    just stays empty for that distro;
  * a rewrite that points at a path the cache does not serve is a 404 at APPLY
    time, on the hypervisor, in the middle of a build.

The second is why the nginx config is read here. A test that only checked the
Python against itself would pass with the cache serving none of it.

Run: pytest apps/slep/tests/test_a_base_image_is_fetched_from_the_cache.py
"""
import io
import os
import re
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.dirname(HERE)
sys.path.insert(0, APP)
NGINX = os.path.join(os.path.dirname(os.path.dirname(APP)),
                     "artifacts", "nginx", "default.conf.template")

from backend import infra  # noqa: E402

CACHE = "http://slop-host:8900"


# --- the function -------------------------------------------------------------
def test_without_a_cache_configured_nothing_changes():
    """Every project that exists today must generate byte-identical Terraform
    until somebody opts in."""
    u = "https://cloud-images.ubuntu.com/noble/current/noble-server-cloudimg-amd64.img"
    assert infra.artifact_cache_url(u, "") == u
    assert infra.artifact_cache_url(u, None if os.getenv("SYSIBLE_ARTIFACTS_URL") else "") == u


def test_a_known_upstream_is_rewritten_to_the_cache():
    got = infra.artifact_cache_url(
        "https://cloud-images.ubuntu.com/noble/current/noble-server-cloudimg-amd64.img", CACHE)
    assert got == CACHE + "/ubuntu/noble/current/noble-server-cloudimg-amd64.img", got


def test_an_unknown_host_is_left_alone():
    """This runs over whatever is in the spec, including a URL typed by hand."""
    u = "https://images.example.invalid/my-own-image.qcow2"
    assert infra.artifact_cache_url(u, CACHE) == u


def test_rewriting_twice_does_not_nest_the_path():
    """A saved spec comes back through here on the next generate."""
    once = infra.artifact_cache_url(
        "https://cloud-images.ubuntu.com/noble/current/noble.img", CACHE)
    assert infra.artifact_cache_url(once, CACHE) == once


def test_a_trailing_slash_on_the_cache_url_does_not_double_up():
    got = infra.artifact_cache_url(
        "https://cloud-images.ubuntu.com/noble/current/noble.img", CACHE + "/")
    assert "//ubuntu" not in got.replace("http://", ""), got
    assert got == CACHE + "/ubuntu/noble/current/noble.img", got


def test_an_empty_url_stays_empty():
    assert infra.artifact_cache_url("", CACHE) == ""
    assert infra.artifact_cache_url(None, CACHE) == ""


# --- the drift guards ---------------------------------------------------------
def test_every_image_host_in_the_picker_is_cacheable():
    """A distro offered in the picker but missing from the rewrite table keeps
    downloading from upstream and nothing says so."""
    hosts = {re.match(r"https://[^/]+/", i["url"]).group(0)
             for i in infra.CLOUD_IMAGES if i.get("url", "").startswith("https://")}
    covered = {p for p, _ in infra._ARTIFACT_PREFIXES}
    missing = sorted(h for h in hosts
                     if not any(p.startswith(h) or h.startswith(p[:len(h)]) for p in covered))
    assert not missing, f"offered in the picker but never cached: {missing}"


def test_every_rewrite_target_is_a_path_the_cache_actually_serves():
    """A path with no nginx location behind it is a 404 at apply time, on the
    hypervisor, half way through a build."""
    conf = io.open(NGINX, encoding="utf-8").read()
    served = set(re.findall(r"^\s*location (/[a-z0-9-]+/)", conf, re.M))
    targets = {path for _, path in infra._ARTIFACT_PREFIXES}
    missing = sorted(targets - served)
    assert not missing, (
        f"rewritten to paths the cache does not serve: {missing}; "
        f"nginx serves {sorted(served)}")


def test_the_cache_does_not_front_paths_nothing_rewrites_to():
    """The other direction, so the two lists stay honest. /local/ is first-party
    and deliberately has no upstream."""
    conf = io.open(NGINX, encoding="utf-8").read()
    served = set(re.findall(r"^\s*location (/[a-z0-9-]+/)", conf, re.M)) - {"/local/"}
    targets = {path for _, path in infra._ARTIFACT_PREFIXES}
    orphans = sorted(served - targets)
    assert not orphans, f"the cache serves paths nothing rewrites to: {orphans}"


# --- it is actually applied ---------------------------------------------------
@pytest.mark.parametrize("site", ['"base_image": ("string", artifact_cache_url(',
                                  "base_image = artifact_cache_url("])
def test_both_hcl_paths_go_through_the_rewrite(site):
    """There are two places a base image becomes Terraform -- the var default and
    the per-group literal -- and covering one of them caches half the runs."""
    src = io.open(os.path.join(APP, "backend", "infra.py"), encoding="utf-8").read()
    assert site in src, f"this HCL path does not use the cache: {site}"
