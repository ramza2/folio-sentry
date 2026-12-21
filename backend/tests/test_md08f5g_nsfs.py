"""F5G-R1 host nsfs metadata regression; no real Docker, PG, or namespace mounts."""
from pathlib import Path
import unittest

import test_md08f5f_r2_volumes as fixtures

p = fixtures.p
t = fixtures.t
BASE = "1 0 8:1 / / rw - ext4 /dev/sda rw\n"
NS = "net:[4026532000]"


def row(target, root=NS, filesystem="nsfs", mount_id=2, dev="0:9"):
    return f"{mount_id} 1 {dev} {root} {target} rw - {filesystem} nsfs rw\n"


class NamespaceMounts(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.Volumes()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()

    def test_f5g_fifteen_unrelated_nsfs_rows(self):
        self.f.mountinfo = BASE + "".join(
            row(f"/run/docker/netns/fixture-{i}", f"net:[{4026532000+i}]", mount_id=i+2)
            for i in range(15))
        self.assertTrue(fixtures.ops.hex64(self.f.inspect()))
        entries = p.parse_mountinfo(self.f.mountinfo)
        self.assertEqual(len(entries), 16)
        self.assertEqual(sum(root is None for _, root, _ in entries), 15)

    def test_known_namespace_types_are_opaque(self):
        for name in ("cgroup", "ipc", "mnt", "net", "pid", "pid_for_children",
                     "time", "time_for_children", "user", "uts"):
            with self.subTest(name=name):
                entries = p.parse_mountinfo(BASE + row("/run/testns", f"{name}:[4026532000]"))
                self.assertEqual(entries[1], ("0:9", None, Path("/run/testns")))

    def test_non_nsfs_namespace_shape_refused(self):
        for fs in ("ext4", "tmpfs", "overlay", "nsfsx"):
            with self.subTest(fs=fs), self.assertRaisesRegex(t.Hold, "VOLUME_PATH"):
                p.parse_mountinfo(BASE + row("/run/testns", filesystem=fs))

    def test_malformed_namespace_root_refused(self):
        for raw in ("net:[x]", "net:[0]", "net:[]", "net:[01]", "net:[1]/child",
                    "newtype:[42]", "net:[123456789012345678901]", "../net:[42]",
                    r"net:\13342\135"):
            with self.subTest(raw=raw), self.assertRaisesRegex(t.Hold, "VOLUME_PATH"):
                p.parse_mountinfo(BASE + row("/run/testns", raw))

    def test_namespace_target_remains_strict(self):
        for target in ("relative", "/run/../ns", "/run//ns", "/run/ns/"):
            with self.subTest(target=target), self.assertRaisesRegex(t.Hold, "VOLUME_PATH"):
                p.parse_mountinfo(BASE + row(target))

    def test_nsfs_absolute_root_is_also_opaque(self):
        entries = p.parse_mountinfo(BASE + row("/run/testns", "/"))
        self.assertIsNone(entries[1][1])
        with self.assertRaisesRegex(t.Hold, "MOUNTINFO_NSFS_ORIGIN"):
            p.mount_origin(Path("/run/testns"), entries)

    def test_opaque_origin_never_falls_back_to_parent(self):
        entries = p.parse_mountinfo(BASE + row("/run/testns"))
        for path in (Path("/run/testns"), Path("/run/testns/child")):
            with self.subTest(path=path), self.assertRaisesRegex(t.Hold, "MOUNTINFO_NSFS_ORIGIN"):
                p.mount_origin(path, entries)
        self.assertEqual(p.mount_origin(Path("/tmp/ordinary"), entries),
                         ("8:1", Path("/tmp/ordinary")))

    def test_opaque_duplicate_mount_still_ambiguous(self):
        entries = p.parse_mountinfo(BASE + row("/run/testns")
                                   + row("/run/testns", "/alias", "ext4", 3, "8:1"))
        with self.assertRaisesRegex(t.Hold, "MOUNTINFO_AMBIGUOUS"):
            p.mount_origin(Path("/run/testns"), entries)

    def test_nsfs_at_or_below_pgdata_remains_hold(self):
        for target in (self.f.data, self.f.data/"child"):
            entries = p.parse_mountinfo(BASE + row(target))
            with self.subTest(target=target), self.assertRaisesRegex(t.Hold, "PGDATA_OVERSHADOWED"):
                p.verify_volume_origin(self.f.mounts, self.f.data, entries)

    def test_nsfs_above_pgdata_remains_hold_even_with_deeper_mount(self):
        entries = p.parse_mountinfo(BASE + row(self.f.data.parent.parent)
                                   + row(self.f.data.parent, "/other", "ext4", 3, "8:1"))
        with self.assertRaisesRegex(t.Hold, "MOUNTINFO_NSFS_OVERLAP"):
            p.verify_volume_origin(self.f.mounts, self.f.data, entries)

    def test_nsfs_covering_or_nested_under_managed_source_remains_hold(self):
        for source, _ in p.MOUNTS:
            for target in (source, source/"hidden"):
                entries = p.parse_mountinfo(BASE + row(target))
                with self.subTest(target=target), self.assertRaisesRegex(t.Hold, "MOUNTINFO_NSFS_OVERLAP"):
                    p.verify_volume_origin(self.f.mounts, self.f.data, entries)

    def test_nsfs_at_other_bind_source_remains_hold(self):
        entries = p.parse_mountinfo(BASE + row(self.f.secret))
        with self.assertRaisesRegex(t.Hold, "MOUNTINFO_NSFS_OVERLAP"):
            p.verify_volume_origin(self.f.mounts, self.f.data, entries)

    def test_ordinary_pgdata_alias_detected_with_unrelated_nsfs(self):
        alias = self.f.base/"alias"
        alias.mkdir()
        self.f.mounts.append(dict(Type="bind", Source=str(alias), Destination="/extra", RW=True))
        entries = p.parse_mountinfo(BASE + row("/run/testns")
                                   + row(alias, str(self.f.data), "ext4", 3, "8:1"))
        with self.assertRaisesRegex(t.Hold, "PGDATA_HOST_ALIAS"):
            p.verify_volume_origin(self.f.mounts, self.f.data, entries)

    def test_namespace_shape_not_allowed_in_docker_volume_source(self):
        with self.assertRaisesRegex(t.Hold, "VOLUME_PATH"):
            p.pgdata_mount([*p.layout(), dict(self.f.volume, Source=NS)])

    def test_ops_transition_default_off_unchanged(self):
        self.assertIs(fixtures.ops.ENABLED, False)
        self.assertIs(t.TRANSITION_ENABLED, False)
