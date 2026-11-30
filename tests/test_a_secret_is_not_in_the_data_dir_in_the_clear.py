"""The at-rest claim, checked against the FILES rather than the column.

vault.py's header says "The database only ever holds ciphertext". test_vault.py
checks that `secrets.value` is a Fernet token and decrypts back — which is the
column, one layer above the thing the claim is about. A value can be ciphertext
in its column and still be sitting in the clear somewhere else in the same
directory: SQLite's write-ahead log holds recent pages verbatim, a freed page
keeps its old bytes until it is reused, and a `VACUUM` rewrites the file without
touching the WAL. "Encrypted at rest" is a property of the bytes on disk.

So this writes a canary through the real write path and greps every file in the
data dir for it. It is the test that would have caught an `-e k=v` or a debug
dump landing a plaintext somewhere incidental, and it is cheap.

It also pins the two file modes the scheme rests on: the key 0600 and the
database 0600. Either at 0644 and the encryption protects nothing from a local
user, who can simply read both.

Note on scope: the key lives beside the database by default, which vault.py's
header is explicit about — it protects a DB-file-only leak, not a theft of the
whole directory, and recommends SLEP_VAULT_KEY_VALUE for anything but a single
host. This test pins what the default scheme does claim, not what it does not.
"""
import os
import pathlib
import stat
import subprocess
import sys
import textwrap

CANARY = "PLAINTEXT-CANARY-9f3a1c-do-not-appear-on-disk"

# Run in a CHILD process: backend.db and backend.vault resolve their paths at
# import time from SLEP_DATA_DIR, and the suite's conftest has already pointed
# them at the shared test dir. A fresh interpreter with its own data dir is the
# only way to see a brand-new vault from first write.
_PROBE = textwrap.dedent('''
    import json, os, pathlib, stat, sys
    os.environ["SLEP_DATA_DIR"] = sys.argv[1]
    sys.path.insert(0, sys.argv[2])
    import backend.db as db, backend.vault as vault
    db.init_db()
    canary = sys.argv[3]
    db.upsert_secret("db_password", vault.encrypt(canary))
    out = {"files": [], "hits": [], "column": ""}
    for p in sorted(pathlib.Path(sys.argv[1]).rglob("*")):
        if not p.is_file():
            continue
        name = str(p.relative_to(sys.argv[1]))
        raw = p.read_bytes()
        out["files"].append([name, stat.S_IMODE(p.stat().st_mode)])
        if canary.encode() in raw:
            out["hits"].append(name)
    out["column"] = dict(db.all_secret_ciphertexts())["db_password"]
    print(json.dumps(out))
''')


def _probe(tmp_path):
    slep_root = str(pathlib.Path(__file__).resolve().parents[1])
    env = {k: v for k, v in os.environ.items()
           if k not in ("SLEP_DATA_DIR", "SLEP_DB", "PYTHONPATH")}
    r = subprocess.run([sys.executable, "-c", _PROBE, str(tmp_path), slep_root, CANARY],
                       capture_output=True, text=True, env=env, cwd=slep_root)
    assert r.returncode == 0, "probe failed:\n%s\n%s" % (r.stdout, r.stderr)
    import json
    return json.loads(r.stdout.strip().splitlines()[-1])


def test_the_plaintext_is_in_no_file_in_the_data_dir(tmp_path):
    """Not the database, not the write-ahead log, not the shared-memory file."""
    got = _probe(tmp_path)
    assert got["files"], "the probe wrote no files at all — it proved nothing"
    assert got["hits"] == [], (
        "the secret's plaintext is readable in: %s (files seen: %s)"
        % (got["hits"], [f for f, _ in got["files"]]))


def test_the_write_ahead_log_was_actually_there_to_be_checked(tmp_path):
    """Guards the test above against passing vacuously. SQLite in WAL mode is
    where a recently written page sits verbatim; if no -wal file existed, the
    interesting half of the check never ran."""
    got = _probe(tmp_path)
    names = [f for f, _ in got["files"]]
    assert any(n.endswith("-wal") for n in names), (
        "no write-ahead log among %s — the plaintext check did not cover it" % names)


def test_the_stored_column_is_a_fernet_token(tmp_path):
    """Belt to test_vault.py's braces, from the same probe: what makes the file
    check meaningful is that the value really is encrypted, not absent."""
    got = _probe(tmp_path)
    assert got["column"].startswith("gAAAAA"), (
        "secrets.value is not a Fernet token: %r" % got["column"][:32])
    assert CANARY not in got["column"]


def test_the_key_and_the_database_are_not_readable_by_other_local_users(tmp_path):
    """Both 0600. Either one at 0644 and a local user reads the key and the
    ciphertext it opens, in the same directory."""
    got = _probe(tmp_path)
    modes = dict(got["files"])
    assert "vault.key" in modes, "no vault.key was created: %s" % list(modes)
    for name, mode in modes.items():
        assert not (mode & 0o077), "%s is mode %o — group/other can read it" % (name, mode)
