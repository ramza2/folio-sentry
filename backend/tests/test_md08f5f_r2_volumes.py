"""D02-R1 synthetic metadata only. No Docker daemon, DB volume or secret access."""
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch, mock_open

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import md08_f5f_prepare as p, md08_f5d_ops as ops
from app import md08_f5d_transition as t


CID = "c"*64
ADDRESS = "172.23.0.4"


class Volumes(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base/"docker"
        self.data = self.root/"volumes"/p.PGDATA_NAME/"_data"
        self.data.mkdir(parents=True)
        self.socket = self.base/"socket"
        self.config = self.base/"config"
        self.certs = self.base/"certs"
        for path in (self.socket,self.config,self.certs):
            path.mkdir()
        self.enterContext(patch.object(p,"SOCKET",self.socket))
        self.enterContext(patch.object(p,"MOUNTS",((self.socket,"/var/run/postgresql"),
                    (self.config,"/managed"),(self.certs,"/run/md08-tls"))))
        self.volume = dict(Type="volume",Name=p.PGDATA_NAME,Driver="local",Source=str(self.data),
                           Destination=p.PGDATA_TARGET,RW=True,Mode="rw",Propagation="")
        self.meta = dict(Name=p.PGDATA_NAME,Driver="local",Scope="local",Mountpoint=str(self.data),
                         HasOptions=False,Project="foliosentry-prod",Volume="pgdata")
        self.secret = self.base/"fake-secret"
        self.secret.write_text("synthetic")
        self.mounts = [*p.layout(),self.volume,dict(Type="bind",Source=str(self.secret),
                      Destination="/run/secrets/folio_db_password",RW=False,Propagation="rprivate")]
        self.obj = dict(Id=CID,Image=p.DB_IMAGE,State=dict(Running=True,Health=dict(Status="healthy")),
                        Config=dict(Labels={"com.docker.compose.project":"foliosentry-prod",
                                            "com.docker.compose.service":"db"}),
                        NetworkSettings=dict(Networks={"foliosentry-prod_private":{"IPAddress":ADDRESS}}),
                        Mounts=self.mounts,ExplicitMounts=None)
        self.mountinfo = "1 0 8:1 / / rw - ext4 /dev/sda rw\n"
        self.machine = Mock(review={"db_cid":CID},db_ip=ADDRESS)

    def inspect(self):
        with patch.object(t,"TRANSITION_ENABLED",True), \
                patch.object(p,"open",mock_open(read_data=self.mountinfo),create=True), \
                patch.object(p.subprocess,"run",side_effect=[
                    Mock(stdout=json.dumps(value).encode()) for value in (self.obj,self.meta,str(self.root))]) as proc:
            result = p.inspect_database(self.machine)
            self.assertTrue(ops.hex64(result))
            commands = [c.args[0] for c in proc.call_args_list]
            self.assertEqual(len(commands),3)
            self.assertEqual(commands[0][3:5],["inspect","--type=container"])
            self.assertEqual(commands[1][3:5],["volume","inspect"])
            self.assertEqual(commands[1][-1],p.PGDATA_NAME)
            self.assertEqual(commands[2][3:5],["info","--format"])
            self.assertNotIn("json .Options",commands[1][-2])
            return result

    def test_default_local_pgdata_and_secret_bind(self):
        self.assertTrue(ops.hex64(self.inspect()))
        self.assertTrue(self.data.is_dir())

    def test_default_root_only_pgdata(self):
        actual = Path.stat
        def no_access(path,*args,**kwargs):
            if path==self.data:
                raise PermissionError("root only")
            return actual(path,*args,**kwargs)
        with patch.object(Path,"stat",no_access):
            self.inspect()

    def test_foreign_volume_rw_and_ro_always_rejected(self):
        for rw in (True,False):
            foreign = dict(self.volume,Name="indirect",Source=str(self.base/"opaque"),
                           Destination="/extra",RW=rw)
            with self.assertRaisesRegex(t.Hold,"PGDATA_VOLUME_COUNT"):
                p.docker_map(dict(self.obj,Mounts=[*self.mounts,foreign]),CID,ADDRESS)
            with self.assertRaisesRegex(t.Hold,"UNVERIFIED_VOLUME"):
                p.verify_host_bind_identity([foreign])

    def test_missing_pgdata(self):
        with self.assertRaisesRegex(t.Hold,"PGDATA_VOLUME_COUNT"):
            p.pgdata_mount(list(p.layout()))

    def test_mount_contract_drift(self):
        for change in (dict(Name="same-looking"),dict(Driver="plugin"),dict(Destination="/alt"),
                       dict(RW=False),dict(RW=1),dict(Mode="ro"),dict(SubPath="child")):
            with self.subTest(change=change),self.assertRaisesRegex(t.Hold,"PGDATA_MOUNT"):
                p.pgdata_mount([*p.layout(),dict(self.volume,**change)])

    def test_nondefault_driver_options_denied_without_reading_values(self):
        for change in (dict(Driver="nfs"),dict(HasOptions=True),dict(HasOptions=None),
                       dict(HasOptions=0),dict(Scope="global"),dict(Project="other"),
                       dict(Volume="other"),dict(Name="alias")):
            with self.subTest(change=change),self.assertRaisesRegex(t.Hold,"PGDATA_VOLUME_METADATA"):
                p.verify_pgdata_volume(self.volume,dict(self.meta,**change),str(self.root))

    def test_volume_mountpoint_and_docker_root_must_agree(self):
        for change in (dict(Mountpoint=str(self.config)),dict(Mountpoint=str(self.data/"child"))):
            with self.assertRaisesRegex(t.Hold,"PGDATA_ORIGIN"):
                p.verify_pgdata_volume(self.volume,dict(self.meta,**change),str(self.root))
        with self.assertRaisesRegex(t.Hold,"PGDATA_ORIGIN"):
            p.verify_pgdata_volume(dict(self.volume,Source=str(self.config)),self.meta,str(self.root))
        with self.assertRaises(t.Hold):
            p.verify_pgdata_volume(self.volume,self.meta,str(self.base/"different-root"))

    def test_overlap_with_pgdata_destination_or_source(self):
        for other in (dict(Type="bind",Source=str(self.data),Destination="/extra",RW=True),
                      dict(Type="bind",Source=str(self.data.parent),Destination="/extra",RW=True),
                      dict(Type="bind",Source=str(self.secret),Destination=p.PGDATA_TARGET+"/child",RW=False),
                      dict(Type="bind",Source=str(self.secret),Destination="/var/lib/postgresql",RW=False)):
            with self.assertRaisesRegex(t.Hold,"PGDATA_OVERLAP"):
                p.pgdata_mount([*self.mounts,other])

    def test_visible_bind_alias_of_managed_source(self):
        # Named local volume reports its normal lexical path. Its parent is
        # overmounted with a physical origin that overlaps managed config.
        alias = self.data.parent
        self.mountinfo += f"2 1 8:1 {self.config} {alias} rw - ext4 /dev/sda rw\n"
        entries = p.parse_mountinfo(self.mountinfo)
        with self.assertRaisesRegex(t.Hold,"PGDATA_HOST_ALIAS"):
            p.verify_volume_origin(self.mounts,self.data,entries)

    def test_visible_mount_under_pgdata_rejected(self):
        for target in (self.data,self.data/"child"):
            entries = p.parse_mountinfo(self.mountinfo+f"2 1 8:1 /alias {target} rw - ext4 /dev/sda rw\n")
            with self.assertRaisesRegex(t.Hold,"PGDATA_OVERSHADOWED"):
                p.verify_volume_origin(self.mounts,self.data,entries)

    def test_physical_alias_bind_to_pgdata(self):
        alias = self.base/"alias"
        alias.mkdir()
        self.mounts.append(dict(Type="bind",Source=str(alias),Destination="/extra",RW=True))
        entries = p.parse_mountinfo(self.mountinfo+f"2 1 8:1 {self.data} {alias} rw - ext4 /dev/sda rw\n")
        with self.assertRaisesRegex(t.Hold,"PGDATA_HOST_ALIAS"):
            p.verify_volume_origin(self.mounts,self.data,entries)

    def test_mountinfo_escaped_paths(self):
        entries = p.parse_mountinfo(self.mountinfo+
            r"2 1 0:9 /folder\040a /mnt\040b rw - tmpfs tmpfs rw"+"\n")
        self.assertEqual(p.mount_origin(Path("/mnt b/file"),entries),("0:9",Path("/folder a/file")))

    def test_mountinfo_ambiguous_and_invalid(self):
        for raw in ("", "invalid", "1 0 8:1 / / rw\n"):
            with self.assertRaises(t.Hold):
                p.parse_mountinfo(raw)
        entries=p.parse_mountinfo(self.mountinfo+"2 1 8:2 / / rw - ext4 /dev/sdb rw\n")
        with self.assertRaisesRegex(t.Hold,"MOUNTINFO_AMBIGUOUS"):
            p.mount_origin(self.data,entries)

    def test_explicit_subpath_driver_config_or_duplicate(self):
        base = dict(Type="volume",Source=p.PGDATA_NAME,Target=p.PGDATA_TARGET,ReadOnly=False)
        for specs in ([dict(base,VolumeOptions={"Subpath":"child"})],
                      [dict(base,VolumeOptions={"DriverConfig":{"Name":"local","Options":{"o":"bind"}}})],
                      [base,base]):
            self.obj["ExplicitMounts"]=specs
            with patch.object(t,"TRANSITION_ENABLED",True),patch.object(p,"_docker_json",return_value=self.obj) as query, \
                    self.assertRaises(t.Hold):
                p.inspect_database(self.machine)
            query.assert_called_once()

    def test_default_explicit_volume_spec(self):
        self.obj["ExplicitMounts"]=[dict(Type="volume",Source=p.PGDATA_NAME,Target=p.PGDATA_TARGET,
                                        ReadOnly=False,VolumeOptions={"NoCopy":False})]
        self.inspect()

    def test_extra_volume_rejected_before_volume_inspect(self):
        self.mounts.append(dict(self.volume,Name="other",Source=str(self.base/"other"),Destination="/extra"))
        with patch.object(t,"TRANSITION_ENABLED",True),patch.object(p,"_docker_json",return_value=self.obj) as query, \
                self.assertRaises(t.Hold):
            p.inspect_database(self.machine)
        query.assert_called_once()

    def test_off_no_docker_or_mountinfo(self):
        with patch.object(p.subprocess,"run") as proc,patch.object(p,"open",create=True) as opened, \
                self.assertRaises(t.Hold):
            p.inspect_database(self.machine)
        proc.assert_not_called()
        opened.assert_not_called()
