"""`DELETE /projects/{pid}/file?path=` deleted the whole project.

_safe_path() contained traversal correctly -- resolve() collapses `..` and
follows symlinks before the check, so `../../etc/passwd` and a planted symlink
both got 400. What it did NOT refuse was the project root ITSELF:

    DELETE /projects/1/file?path=     -> 200 {"status": "deleted", "path": ""}

delete_path resolved that to the project directory, saw a directory, and called
shutil.rmtree on it. Every file, every subdirectory, and .git with the project's
whole history. db.project_dir() then recreates the empty directory on the next
request, so the project still LOOKS like it exists -- silent total data loss
from a request that reads like a no-op, available to an operator role and to any
UI bug that sends an empty string. `path=.` and `path=a/..` did it too.

The same missing validation made three other inputs unhandled 500s: `PUT
path=.` (IsADirectoryError), rename with an empty `from` (OSError EINVAL), and
any path with a NUL byte (ValueError out of pathlib, before the comparison ran).

All four come from one chokepoint, so they are fixed and tested at one.
"""
import pytest

import backend.db as db


def _root(project):
    return db.project_dir(project["id"])


def _seed(project):
    """A project with something in it, so a wipe is visible."""
    root = _root(project)
    (root / "main.tf").write_text('resource "null_resource" "a" {}')
    (root / "roles").mkdir(exist_ok=True)
    (root / "roles" / "site.yml").write_text("- hosts: all")
    (root / ".git").mkdir(exist_ok=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main")
    return root


class TestTheProjectDirectoryIsNotAFile:
    @pytest.mark.parametrize("path", ["", ".", "./", "a/..", "roles/../", "/"])
    def test_delete_refuses_to_target_the_project_root(self, client, project, path):
        root = _seed(project)
        r = client.request("DELETE", "/projects/%d/file" % project["id"],
                           params={"path": path})
        assert r.status_code == 400, \
            "path=%r was accepted: %s" % (path, r.json())
        assert "project directory itself" in r.json()["detail"], r.json()
        # The point of the test: the tree is still there.
        assert (root / "main.tf").exists(), "path=%r deleted the project" % path
        assert (root / "roles" / "site.yml").exists()
        assert (root / ".git" / "HEAD").exists(), "it took the git history too"

    def test_the_message_says_where_to_delete_a_project_properly(self, client, project):
        _seed(project)
        r = client.request("DELETE", "/projects/%d/file" % project["id"],
                           params={"path": ""})
        assert "project list" in r.json()["detail"].lower(), \
            "refusing is only half an answer: %s" % r.json()["detail"]

    @pytest.mark.parametrize("path", [".", ""])
    def test_write_does_not_500_on_the_root(self, client, project, path):
        _seed(project)
        r = client.put("/projects/%d/file" % project["id"],
                       json={"path": path, "content": "x"})
        assert r.status_code == 400, r.status_code
        assert r.status_code != 500

    def test_create_does_not_claim_to_have_made_the_root(self, client, project):
        _seed(project)
        r = client.post("/projects/%d/file" % project["id"],
                        json={"path": ".", "type": "dir"})
        assert r.status_code == 400, \
            "it reported 'created' for a directory that already was the project"

    def test_rename_does_not_500_on_an_empty_source(self, client, project):
        _seed(project)
        r = client.post("/projects/%d/file/rename" % project["id"],
                        json={"from": "", "to": "moved"})
        assert r.status_code == 400, r.status_code


class TestAMalformedPathIsRefusedNotCrashed:
    def test_a_null_byte_is_a_400_not_a_500(self, client, project):
        _seed(project)
        r = client.get("/projects/%d/file" % project["id"],
                       params={"path": "roles/\x00/site.yml"})
        assert r.status_code == 400, r.status_code
        assert "null byte" in r.json()["detail"].lower(), r.json()


class TestContainmentStillHolds:
    """The part that was already right must stay right."""

    @pytest.mark.parametrize("path", [
        "../../etc/passwd",
        "..%2f..%2fetc%2fpasswd",
        "roles/../../../../etc/shadow",
        "/etc/passwd",
    ])
    def test_a_path_cannot_escape_the_project(self, client, project, path):
        _seed(project)
        r = client.get("/projects/%d/file" % project["id"], params={"path": path})
        assert r.status_code in (400, 404), r.status_code
        assert "root:" not in r.text, "it served a file from outside the project"

    def test_a_symlink_out_of_the_project_is_not_followed(self, client, project):
        root = _seed(project)
        (root / "escape").symlink_to("/etc/passwd")
        r = client.get("/projects/%d/file" % project["id"],
                       params={"path": "escape"})
        assert r.status_code == 400, \
            "a symlink walked out of the project: %s" % r.text[:120]
        assert "root:" not in r.text


class TestRealFileWorkStillWorks:
    """None of the above is worth anything if the IDE stopped working."""

    def test_the_normal_edit_cycle_is_untouched(self, client, project):
        pid = project["id"]
        _seed(project)
        assert client.post("/projects/%d/file" % pid,
                           json={"path": "deep/nested/new.yml",
                                 "content": "- name: hi"}).status_code == 200
        r = client.get("/projects/%d/file" % pid, params={"path": "deep/nested/new.yml"})
        assert r.status_code == 200 and "name: hi" in r.json()["content"]
        assert client.put("/projects/%d/file" % pid,
                          json={"path": "deep/nested/new.yml",
                                "content": "- name: changed"}).status_code == 200
        assert "changed" in client.get("/projects/%d/file" % pid,
                                       params={"path": "deep/nested/new.yml"}).json()["content"]
        assert client.post("/projects/%d/file/rename" % pid,
                           json={"from": "deep/nested/new.yml",
                                 "to": "deep/nested/renamed.yml"}).status_code == 200
        assert client.request("DELETE", "/projects/%d/file" % pid,
                              params={"path": "deep/nested/renamed.yml"}).status_code == 200
        assert client.request("DELETE", "/projects/%d/file" % pid,
                              params={"path": "deep"}).status_code == 200, \
            "deleting a real subdirectory must still work"
        assert not (_root(project) / "deep").exists()
        assert (_root(project) / "main.tf").exists()
