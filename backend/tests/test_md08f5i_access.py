"""Synthetic split UID policy; no Docker, operating files, approvals or KIS."""
import errno
import os
import stat
import struct
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app import md08_f5d_transition as tx
from app import md08_f5f_prepare as prep
from app import md08_f5h_prepare as h
from app import md08_f5i_access as access
from test_md08f5h_prepare import config

HOST = os.geteuid()
READER = 70 if HOST != 70 else 71
POLICY = access.ConfigAccess(HOST, READER)
OLD = tx.Config(b"old hba\n", b"ssl = off\n")
NEW = tx.Config(b"new hba\n", b"ssl = on\n")


def with_profile():
    d = config()
    d["db_host_uid"] = 70
    d["config_access"] = access.ConfigAccess(1000, 70).record()
    return d


def test_explicit_split_review_keeps_hold():
    data = with_profile()
    result = h.config_review(data)
    assert result["config_access"] == access.ConfigAccess(1000, 70).describe()
    assert result["config_access"]["file_mode"] == "0640"
    assert result["config_access"]["private_key_mode"] == "0600"
    assert result["production_admission"] == "HOLD"
    assert result["apply_enabled"] is False


@pytest.mark.parametrize("change", [
    {"schema": "unknown"}, {"host_uid": 70}, {"db_host_uid": 71}, {"db_host_uid": True},
    {"db_host_uid": 0}, {"db_host_uid": 2**32-1}, {"group_access": "r--"},
])
def test_bad_review_profile(change):
    d = with_profile()
    d["config_access"].update(change)
    with pytest.raises(tx.Hold):
        h.config_review(d)


@pytest.mark.parametrize("directory,owner,reader", [(False,6,4), (True,7,5)])
def test_exact_linux_acl_encoding(directory, owner, reader):
    raw = access.ConfigAccess(1000,70).acl(directory)
    assert struct.unpack_from("<I", raw)[0] == 2
    assert list(struct.iter_unpack("<HHI", raw[4:])) == [
        (1,owner,0xffffffff),(2,reader,70),(4,0,0xffffffff),(16,reader,0xffffffff),(32,0,0xffffffff)]


@pytest.fixture
def fake_acl(monkeypatch):
    """Kernel ACL simulation for the sandbox's single UID namespace.

    The real filesystem still enforces inode/alias/link and rename checks.
    Only the POSIX ACL system calls and the mode mask projection are modelled.
    """
    store = {}
    held = []
    def identity(fd):
        st = os.fstat(fd)
        return st.st_dev, st.st_ino
    def get(fd, name):
        val = store.get((identity(fd), name))
        if val is None:
            raise OSError(errno.ENODATA, "fixture")
        return val
    def set_(fd, name, value, flags):
        assert flags == os.XATTR_CREATE and name == access.ACL
        key = (identity(fd), name)
        if key in store:
            raise OSError(errno.EEXIST, "fixture")
        store[key] = value
        held.append(os.dup(fd))  # keep replaced inode allocated until fixture tears down
        os.fchmod(fd, POLICY.mode(stat.S_ISDIR(os.fstat(fd).st_mode)))
    monkeypatch.setattr(access.os, "getxattr", get)
    monkeypatch.setattr(access.os, "setxattr", set_)
    try:
        yield store
    finally:
        for fd in held:
            os.close(fd)


@pytest.fixture
def staged(tmp_path, monkeypatch, fake_acl):
    folder = tmp_path / "managed"
    folder.mkdir(mode=0o700)
    fd = os.open(folder, os.O_DIRECTORY | os.O_RDONLY)
    try:
        POLICY.publish_new_directory(fd)
    finally:
        os.close(fd)
    for name, data in (("pg_hba.conf", OLD.hba), ("md08-tls.conf", OLD.tls),
                       ("postgresql.conf", prep.startup_wrapper())):
        fd = os.open(folder/name, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        try:
            assert os.write(fd, data) == len(data)
            POLICY.publish_new_file(fd)
        finally:
            os.close(fd)
    monkeypatch.setattr(prep, "CONFIG", folder)
    monkeypatch.setattr(prep, "HBA", folder/"pg_hba.conf")
    monkeypatch.setattr(prep, "TLS", folder/"md08-tls.conf")
    # The fixture simulates the fixed wrapper path identity by rewinding
    # the existing wrapper bytes under the new path constants.
    (folder/"postgresql.conf").write_bytes(prep.startup_wrapper())
    return folder


def acl_of(path, name=access.ACL):
    fd = os.open(path, os.O_RDONLY)
    try:
        return os.getxattr(fd, name)
    finally:
        os.close(fd)


def test_split_forward_reverse(staged, monkeypatch):
    reload = Mock(return_value=True)
    files = tx.ConfigFiles(prep.HBA, prep.TLS, reload, access=POLICY)
    with pytest.raises(tx.Hold):
        files.compare_replace_reload(OLD, NEW)
    monkeypatch.setattr(tx, "TRANSITION_ENABLED", True)
    inode = prep.HBA.stat().st_ino
    wrapper = (staged/"postgresql.conf").read_bytes()
    assert files.compare_replace_reload(OLD, NEW)
    assert prep.HBA.stat().st_ino != inode
    assert files.compare_replace_reload(NEW, OLD)
    assert files.config_matches(OLD)
    for path in (prep.HBA, prep.TLS):
        assert acl_of(path) == POLICY.acl(False)
        assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert (staged/"postgresql.conf").read_bytes() == wrapper
    assert set(os.listdir(staged)) == access.CONFIG_NAMES
    assert reload.call_count == 2


@pytest.mark.parametrize("path_kind,delta", [("file","wrong_reader"), ("file","group_read"),
    ("file","reader_write"), ("file","other_read"), ("file","extra_named"),
    ("dir","wrong_reader"), ("dir","reader_write"), ("dir","default")])
def test_acl_drift_refused(staged, fake_acl, monkeypatch, path_kind, delta):
    path = prep.HBA if path_kind == "file" else staged
    st = path.stat()
    key = (st.st_dev, st.st_ino)
    if delta == "default":
        fake_acl[(key,access.DEFAULT_ACL)] = POLICY.acl(True)
    else:
        buf = bytearray(fake_acl[(key,access.ACL)])
        if delta == "wrong_reader":
            struct.pack_into("<I",buf,16, READER+1)
        elif delta == "group_read":
            struct.pack_into("<H",buf,22,4)
        elif delta == "reader_write":
            struct.pack_into("<H",buf,14,6)
        elif delta == "other_read":
            struct.pack_into("<H",buf,38,4)
        else:
            buf.extend(b"extra")
        fake_acl[(key,access.ACL)] = bytes(buf)
    reload = Mock(return_value=True)
    files = tx.ConfigFiles(prep.HBA, prep.TLS, reload, access=POLICY)
    monkeypatch.setattr(tx, "TRANSITION_ENABLED", True)
    with pytest.raises(tx.Hold):
        files.compare_replace_reload(OLD, NEW)
    assert prep.HBA.read_bytes() == OLD.hba
    assert prep.TLS.read_bytes() == OLD.tls
    reload.assert_not_called()


def test_acl_set_failure_no_mutation(staged, monkeypatch):
    def fail(*args):
        raise OSError(errno.EOPNOTSUPP, "fixture")
    monkeypatch.setattr(access.os, "setxattr", fail)
    monkeypatch.setattr(tx, "TRANSITION_ENABLED", True)
    reload = Mock(return_value=True)
    files = tx.ConfigFiles(prep.HBA, prep.TLS, reload, access=POLICY)
    with pytest.raises(tx.Hold, match="CONFIG_ACL_SET"):
        files.compare_replace_reload(OLD, NEW)
    assert prep.HBA.read_bytes() == OLD.hba
    assert prep.TLS.read_bytes() == OLD.tls
    assert set(os.listdir(staged)) == access.CONFIG_NAMES
    reload.assert_not_called()


def test_partial_forward_exact_reverse(staged, monkeypatch):
    reload = Mock(return_value=True)
    files = tx.ConfigFiles(prep.HBA, prep.TLS, reload, access=POLICY)
    check = files._guard_change
    def fail(expected):
        if expected == tx.Config(NEW.hba, OLD.tls):
            raise tx.Hold("TIMER")
        check(expected)
    monkeypatch.setattr(tx, "TRANSITION_ENABLED", True)
    monkeypatch.setattr(files, "_guard_change", fail)
    with pytest.raises(tx.Hold, match="TIMER"):
        files.compare_replace_reload(OLD, NEW)
    mixed = tx.Config(NEW.hba, OLD.tls)
    assert files.config_matches(mixed)
    reload.assert_not_called()
    monkeypatch.setattr(files, "_guard_change", check)
    assert files.compare_replace_reload(mixed, OLD)
    assert files.config_matches(OLD)
    assert acl_of(prep.HBA) == acl_of(prep.TLS) == POLICY.acl(False)


def test_symlink_and_hardlink_blocked(staged, monkeypatch):
    files = tx.ConfigFiles(prep.HBA, prep.TLS, Mock(return_value=True), access=POLICY)
    link = staged/"link"
    prep.HBA.rename(link)
    prep.HBA.symlink_to(link)
    with pytest.raises((OSError, tx.Hold)):
        files.config_matches(OLD)
    prep.HBA.unlink()
    os.link(link, prep.HBA)
    with pytest.raises(tx.Hold, match="CONFIG_ACCESS_MODE"):
        files.config_matches(OLD)


def test_non_managed_path_blocked(tmp_path, monkeypatch):
    files = tx.ConfigFiles(tmp_path/"pg_hba.conf",tmp_path/"md08-tls.conf",Mock(),access=POLICY)
    with pytest.raises(tx.Hold,match="MANAGED_PATHS"):
        files.config_matches(OLD)


def test_temp_replacement_not_deleted(staged, monkeypatch):
    reload = Mock(return_value=True)
    files = tx.ConfigFiles(prep.HBA, prep.TLS, reload, access=POLICY)
    def interference(expected):
        tmp = staged/files._inflight
        tmp.rename(staged/"moved-by-fixture")
        tmp.write_bytes(b"foreign")
    monkeypatch.setattr(files, "_guard_change", interference)
    monkeypatch.setattr(tx, "TRANSITION_ENABLED", True)
    with pytest.raises((tx.Hold, OSError)):
        files.compare_replace_reload(OLD, NEW)
    assert prep.HBA.read_bytes() == OLD.hba
    assert any(path.read_bytes() == b"foreign" for path in staged.glob(".md08-*"))
    reload.assert_not_called()


def proc(uid, gid, pid):
    return f"Name:\tpostgres\nUid:\t{uid} {uid} {uid} {uid}\nGid:\t{gid} {gid} {gid} {gid}\nNSpid:\t{pid}\n"


def test_mapped_uid_corroboration():
    host, inside = access.proc_status(proc(100070,100070,"123 1")), access.proc_status(proc(70,70,"1"))
    assert access.corroborate_uid(access.ConfigAccess(1000,100070),host,inside,
                                  "0 100000 65536\n","0 100000 65536\n",123) == 70
    with pytest.raises(tx.Hold,match="CONFIG_UID_MAPPING"):
        access.corroborate_uid(access.ConfigAccess(1000,70),host,inside,
                               "0 100000 65536\n","0 100000 65536\n",123)


@pytest.mark.parametrize("mapping", ["", "0 1 10\n0 20 100\n", "0 10 100\n100 20 50\n",
                                   "0 0 10\n", "0 0 -1\n", "0 4294967295 2\n"])
def test_uid_map_bad(mapping):
    with pytest.raises(tx.Hold,match="DB_USERNS_MAP"):
        access.mapped_id(mapping,70)


def generation(**changes):
    from dataclasses import replace
    return replace(prep.DatabaseGeneration("a"*64,prep.DB_IMAGE,123,"start","111",
                   ("host",),("inside",),"uidmap","gidmap",70), **changes)


@pytest.mark.parametrize("changes", [
    {"pid":124}, {"started":"restarted"}, {"process_start":"222"},
    {"gidmap":"changed"}, {"host":("new",)}, {"inside":("new",)},
])
def test_generation_change_after_mount_check(staged, monkeypatch, changes):
    machine = SimpleNamespace(review={"config_access":POLICY.record(),"db_cid":"a"*64})
    monkeypatch.setattr(prep,"inspect_database",Mock(return_value="same"))
    monkeypatch.setattr(prep,"database_generation",
                        Mock(side_effect=[generation(),generation(**changes)]))
    with pytest.raises(tx.Hold,match="DB_GENERATION_DRIFT"):
        prep.verify_config_access(machine)


@pytest.mark.parametrize("name", ["pg_hba.conf","md08-tls.conf"])
def test_pair_change_while_key_metadata_checked(staged, monkeypatch, name):
    machine = SimpleNamespace(review={"config_access":POLICY.record(),"db_cid":"a"*64})
    monkeypatch.setattr(prep,"inspect_database",Mock(return_value="same"))
    monkeypatch.setattr(prep,"database_generation",Mock(return_value=generation()))
    def change(*args):
        (staged/name).write_bytes(b"altered bytes still same ACL\n")
        return "70:600:8180:1:500"
    monkeypatch.setattr(prep,"_db_exec_metadata",change)
    with pytest.raises(tx.Hold,match="CONFIG_PAIR_DRIFT"):
        prep.verify_config_access(machine,key=True,expected=OLD)


def test_unchanged_uid_and_acl_wrong_pair_refused(staged, monkeypatch):
    machine = SimpleNamespace(review={"config_access":POLICY.record(),"db_cid":"a"*64})
    monkeypatch.setattr(prep,"inspect_database",Mock(return_value="same"))
    monkeypatch.setattr(prep,"database_generation",Mock(return_value=generation()))
    with pytest.raises(tx.Hold,match="CONFIG_PAIR_DRIFT"):
        prep.verify_config_access(machine,expected=NEW)
    observation = prep.verify_config_access(machine,expected=OLD)
    assert observation.config == OLD and observation.policy == POLICY
    assert observation.generation == generation()


@pytest.mark.parametrize("row", [None, ("other","1800000000.000001"),
    ("12345","NaN"), ("12345","0.000000"), ("12345","1800000000"),
    ("12345",1800000000.0), ("12345","1800000000.000001","extra")])
def test_sql_postmaster_generation_rejects_unbound_or_invalid(row):
    db = Mock()
    db.execute.return_value.fetchone.return_value = row
    with pytest.raises(tx.Hold,match="DB_SQL_GENERATION"):
        prep.sql_postmaster_generation(db,"12345")


def test_sql_postmaster_generation_binds_cluster_and_precise_timestamp():
    db = Mock()
    row = ("12345","1800000000.000001")
    db.execute.return_value.fetchone.return_value = row
    assert prep.sql_postmaster_generation(db,"12345") == row
    sql = db.execute.call_args.args[0]
    assert "pg_postmaster_start_time()" in sql and "pg_control_system()" in sql


def test_same_cid_restart_blocks_managed_rename(staged, monkeypatch):
    from app import md08_f5d_site as site
    from contextlib import nullcontext
    machine = SimpleNamespace(review={"config_access":POLICY.record(),"db_cid":"a"*64,
        "cluster":"12345","transition":{"hba_path":str(prep.HBA),"tls_include":str(prep.TLS),
                                       "action":"rollback"}},
        root=staged.parent, local_admin=lambda:nullcontext(Mock()))
    monkeypatch.setattr(tx,"TRANSITION_ENABLED",True)
    monkeypatch.setattr(prep,"inspect_database",Mock(return_value="same"))
    monkeypatch.setattr(prep,"database_generation",Mock(return_value=generation()))
    monkeypatch.setattr(prep,"sql_postmaster_generation",Mock(return_value=("12345","1800000000.000001")))
    monkeypatch.setattr(prep,"mapped_bytes",Mock())
    helper = site.MaintenanceSite(machine)
    helper._active = True
    helper._target = NEW
    helper._observation = prep.verify_config_access(machine,expected=OLD)
    helper.access = helper._observation.policy
    helper._sql_generation = ("12345","1800000000.000001")
    helper.quiet = Mock(return_value=True)
    inode = prep.HBA.stat().st_ino
    prep.database_generation.return_value = generation(started="restarted")
    with pytest.raises(tx.Hold,match="CONFIG_ACCESS_DRIFT"):
        helper.compare_replace_reload(OLD,NEW)
    assert prep.HBA.stat().st_ino == inode and helper.config_matches(OLD)
    assert set(os.listdir(staged)) == access.CONFIG_NAMES
    prep.mapped_bytes.assert_not_called()


def test_live_guard_checks_drift_wrapper_key_mount(staged, monkeypatch):
    machine = SimpleNamespace(review={"config_access":POLICY.record(),"db_cid":"a"*64})
    monkeypatch.setattr(prep,"inspect_database",Mock(return_value="same"))
    monkeypatch.setattr(prep,"database_generation",Mock(return_value=generation()))
    meta = Mock(return_value="70:600:8180:1:500")
    monkeypatch.setattr(prep,"_db_exec_metadata",meta)
    assert prep.verify_config_access(machine,key=True).policy == POLICY
    assert meta.call_args.args[-1] == "/run/md08-tls/server.key"
    meta.return_value = "70:640:81a0:1:500"
    with pytest.raises(tx.Hold,match="DB_KEY_METADATA"):
        prep.verify_config_access(machine,key=True)
    assert prep.verify_config_access(machine,key=False).policy == POLICY
    (staged/"unknown").write_text("fixture")
    with pytest.raises(tx.Hold,match="CONFIG_DIRECTORY_SET"):
        prep.verify_config_access(machine)
    (staged/"unknown").unlink()
    (staged/"postgresql.conf").write_text("altered")
    with pytest.raises(tx.Hold,match="STARTUP_WRAPPER_DRIFT"):
        prep.verify_config_access(machine)
    (staged/"postgresql.conf").write_bytes(prep.startup_wrapper())
    prep.inspect_database.side_effect = ["same","changed"]
    with pytest.raises(tx.Hold,match="CONFIG_MOUNT_DRIFT"):
        prep.verify_config_access(machine)


def test_real_kernel_acl_or_fail_closed(tmp_path):
    """On hosted Linux CI the kernel ACL must round-trip; the restricted
    cloud namespace cannot map UID 70 and must explicitly reject rather
    than bypass the guard. No sudo/chown/real resources."""
    folder = tmp_path/"kernel"
    folder.mkdir(mode=0o700)
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            POLICY.publish_new_directory(fd)
        except tx.Hold as exc:
            assert not os.environ.get("GITHUB_ACTIONS"), "Hosted Linux ACL must pass"
            assert str(exc) in ("CONFIG_ACL_SET","CONFIG_ACL_UNAVAILABLE")
            assert stat.S_IMODE(os.fstat(fd).st_mode) == 0o700
        else:
            assert POLICY.check(fd,directory=True).st_mode == stat.S_IFDIR | 0o750
            fp = os.open("pg_hba.conf",os.O_CREAT | os.O_EXCL | os.O_RDWR,0o600,dir_fd=fd)
            try:
                os.write(fp,b"synthetic\n")
                POLICY.publish_new_file(fp)
                assert POLICY.check(fp).st_mode == stat.S_IFREG | 0o640
                assert os.getxattr(fp,access.ACL) == POLICY.acl(False)
            finally:
                os.close(fp)
    finally:
        os.close(fd)


def test_database_uid_identity_and_drift(monkeypatch):
    machine = SimpleNamespace(review={"db_cid":"a"*64})
    identity = dict(id="a"*64,image=prep.DB_IMAGE,pid=123,running=True,
                    started="synthetic",privileged=False,pid_mode="")
    monkeypatch.setattr(tx,"TRANSITION_ENABLED",True)
    monkeypatch.setattr(prep,"_docker_json",Mock(return_value=identity))
    monkeypatch.setattr(prep,"_process_start",Mock(return_value="111"))
    values = {"status":proc(70,70,"123 1"),"uid_map":"0 0 4294967295\n","gid_map":"0 0 4294967295\n"}
    monkeypatch.setattr(prep,"_proc_read",lambda path: values[path.split("/")[-1]])
    monkeypatch.setattr(prep,"_db_exec_metadata",Mock(return_value=proc(70,70,"1")))
    observed = prep.database_generation(machine,access.ConfigAccess(HOST,70))
    assert observed.uid == 70
    assert (observed.cid,observed.image,observed.pid,observed.started,observed.process_start) == (
        "a"*64,prep.DB_IMAGE,123,"synthetic","111")
    assert observed.host == access.proc_status(values["status"])
    assert observed.inside == access.proc_status(proc(70,70,"1"))
    assert (observed.uidmap,observed.gidmap) == (values["uid_map"],values["gid_map"])
    prep._process_start.side_effect = ["111","222"]
    with pytest.raises(tx.Hold,match="DB_PID_DRIFT"):
        prep.database_generation(machine,access.ConfigAccess(HOST,70))
    identity["privileged"] = True
    with pytest.raises(tx.Hold,match="DB_PID_IDENTITY"):
        prep.database_generation(machine,access.ConfigAccess(HOST,70))


def test_live_ro_mode_contradiction():
    addr, cid = "10.0.0.2", "a"*64
    obj = {"Id":cid,"Image":prep.DB_IMAGE,"State":{"Running":True,"Health":{"Status":"healthy"}},
           "Config":{"Labels":{"com.docker.compose.project":"foliosentry-prod",
                               "com.docker.compose.service":"db"}},
           "NetworkSettings":{"Networks":{"foliosentry-prod_private":{"IPAddress":addr}}},
           "Mounts":[dict(m) for m in prep.layout()]}
    assert prep.docker_map(obj,cid,addr)
    next(m for m in obj["Mounts"] if m["Source"] == str(prep.CONFIG))["Mode"] = "rw"
    with pytest.raises(tx.Hold,match="DIRECTORY_BIND"):
        prep.docker_map(obj,cid,addr)


def test_unknown_acl_not_equivalent_to_absence(monkeypatch):
    def denied(*args):
        raise OSError(errno.EACCES, "fixture")
    monkeypatch.setattr(access.os,"getxattr",denied)
    with pytest.raises(tx.Hold,match="CONFIG_ACL_UNAVAILABLE"):
        access._xattr(1,access.ACL)
